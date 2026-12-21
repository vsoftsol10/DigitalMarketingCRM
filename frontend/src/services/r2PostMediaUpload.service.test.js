import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const frontendRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);
const servicePath = path.join(
  frontendRoot,
  "src/services/r2PostMediaUpload.service.js",
);

function dataModule(source) {
  return `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
}

async function loadService(state) {
  globalThis.__r2PostUploadTestState = state;
  const moduleNonce = `${Date.now()}-${Math.random()}`;
  const axios = dataModule(`
    const state = globalThis.__r2PostUploadTestState;
    export default {
      create(config) {
        state.clientConfig = config;
        state.r2Client.interceptors = {
          request: { use(interceptor) { state.requestInterceptor = interceptor; } },
        };
        return state.r2Client;
      },
    };
  ` + `\n// ${moduleNonce}`);
  const api = dataModule(`
    export default globalThis.__r2PostUploadTestState.djangoApi;
  ` + `\n// ${moduleNonce}`);
  let source = await readFile(servicePath, "utf8");
  source = source.replace('from "axios"', `from "${axios}"`);
  source = source.replace('from "../api/axios"', `from "${api}"`);
  return (await import(dataModule(source))).default;
}

function success(data) {
  return { data: { success: true, data } };
}

function createState({ sessionForFile, completionForId, statusForId }) {
  const state = {
    apiCalls: [],
    statusCalls: [],
    putCalls: [],
    clientConfig: null,
    requestInterceptor: null,
    r2Client: {
      async put(url, file, requestConfig) {
        const config = {
          ...state.clientConfig,
          ...requestConfig,
          headers: {
            Authorization: "inherited-jwt-must-be-removed",
            ...(state.clientConfig?.headers || {}),
            ...(requestConfig.headers || {}),
          },
        };
        const sanitizedConfig = state.requestInterceptor(config);
        state.putCalls.push({ url, file, config: sanitizedConfig });
        sanitizedConfig.onUploadProgress?.({ loaded: file.size });
        return { status: 200 };
      },
    },
    djangoApi: {
      async post(url, body, config = {}) {
        state.apiCalls.push({ url, body, config });
        if (url.endsWith("/complete/")) {
          return completionForId(body.upload_id);
        }
        return sessionForFile(body.filename);
      },
      async get(url, config = {}) {
        state.statusCalls.push({ url, config });
        return statusForId
          ? statusForId(url)
          : completionForId(url.split("/").at(-2));
      },
    },
  };
  return state;
}

const completedUpload = (uploadId, file) => success({
  upload_id: uploadId,
  status: "COMPLETED",
  public_url: `https://media.example/${file}`,
  file_size: 1234,
  metadata: { content_type: "image/png", width: 1200, height: 800 },
});

test("R2 upload uses authenticated Django calls and a bare PUT client", async () => {
  const state = createState({
    sessionForFile: () => success({
      upload_id: "upload-1",
      upload_url: "https://signed-r2.example/put?signature=private",
      public_url: "https://media.example/pending.png",
      method: "PUT",
      headers: { "Content-Type": "image/png" },
    }),
    completionForId: () => completedUpload("upload-1", "image.png"),
  });
  const service = await loadService(state);
  const file = { name: "image.png", type: "image/png", size: 1234 };
  const progress = [];
  let uploadedBeforeVerify = false;

  const result = await service.uploadToR2("ORG-1", file, {
    onProgress: (loaded, total) => progress.push([loaded, total]),
    onUploaded: () => { uploadedBeforeVerify = true; },
  });

  assert.deepEqual(state.apiCalls.map((call) => call.url), [
    "/media/organizations/ORG-1/upload-sessions/",
    "/media/organizations/ORG-1/upload-sessions/complete/",
  ]);
  assert.deepEqual(state.apiCalls[0].body, {
    filename: "image.png",
    content_type: "image/png",
    file_size: 1234,
  });
  assert.deepEqual(state.apiCalls[1].body, { upload_id: "upload-1" });
  assert.equal(state.putCalls.length, 1);
  assert.equal(state.putCalls[0].url, "https://signed-r2.example/put?signature=private");
  assert.strictEqual(state.putCalls[0].file, file);
  assert.deepEqual(state.putCalls[0].config.headers, { "Content-Type": "image/png" });
  assert.equal(state.putCalls[0].config.withCredentials, false);
  assert.equal("Content-Length" in state.putCalls[0].config.headers, false);
  assert.equal("Authorization" in state.putCalls[0].config.headers, false);
  assert.equal("authorization" in state.putCalls[0].config.headers, false);
  assert.equal(uploadedBeforeVerify, true);
  assert.equal(progress.at(-1)[0], file.size);
  assert.deepEqual(result, {
    upload_id: "upload-1",
    upload_session_id: "upload-1",
    status: "COMPLETED",
    public_url: "https://media.example/image.png",
    file_size: 1234,
    metadata: { content_type: "image/png", width: 1200, height: 800 },
  });
});

test("multiple files receive independent sessions and completion checks", async () => {
  const state = createState({
    sessionForFile: (filename) => success({
      upload_id: `upload-${filename}`,
      upload_url: `https://signed-r2.example/${filename}`,
      method: "PUT",
      headers: { "Content-Type": "image/jpeg" },
    }),
    completionForId: (uploadId) => completedUpload(
      uploadId,
      uploadId.replace("upload-", ""),
    ),
  });
  const service = await loadService(state);
  const files = [
    { name: "one.jpg", type: "image/jpeg", size: 1234 },
    { name: "two.jpg", type: "image/jpeg", size: 5678 },
  ];

  const completed = await Promise.all(
    files.map((file) => service.uploadToR2("ORG-1", file)),
  );

  assert.equal(state.putCalls.length, 2);
  assert.deepEqual(completed.map((item) => item.upload_id), [
    "upload-one.jpg",
    "upload-two.jpg",
  ]);
  assert.deepEqual(completed.map((item) => item.status), ["COMPLETED", "COMPLETED"]);
});

test("direct PUT forwards the actual byte totals and reports 100 only on success", async () => {
  const state = createState({
    sessionForFile: () => success({}),
    completionForId: () => success({}),
  });
  const service = await loadService(state);
  const progress = [];
  let resolvePut;
  state.r2Client.put = async (_url, _file, config) => {
    config.onUploadProgress({ loaded: 37, total: 148, lengthComputable: true });
    await new Promise((resolve) => { resolvePut = resolve; });
    return { status: 200 };
  };
  const file = { name: "video.mp4", type: "video/mp4", size: 148 };
  const upload = service.uploadBinary({
    upload_url: "https://signed-r2.example/video",
    headers: { "Content-Type": "video/mp4" },
  }, file, {
    onProgress: (loaded, total) => progress.push([loaded, total]),
  });

  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(progress, [[37, 148]], "100% must wait for the successful PUT response");
  resolvePut();
  await upload;
  assert.deepEqual(progress, [[37, 148], [148, 148]]);
});

test("a failed direct PUT does not call upload completion", async () => {
  const state = createState({
    sessionForFile: () => success({
      upload_id: "upload-failed",
      upload_url: "https://signed-r2.example/put",
      method: "PUT",
      headers: { "Content-Type": "video/mp4" },
    }),
    completionForId: () => assert.fail("completion must not run after failed PUT"),
  });
  state.r2Client.put = async () => {
    throw new Error("R2 PUT failed");
  };
  const service = await loadService(state);

  await assert.rejects(
    service.uploadToR2("ORG-1", { name: "clip.mp4", type: "video/mp4", size: 5 }),
    /R2 PUT failed/,
  );
  assert.equal(state.apiCalls.length, 1);
});

test("completion failure preserves the session for an idempotent retry", async () => {
  let completionAttempts = 0;
  const state = createState({
    sessionForFile: () => success({
      upload_id: "upload-retry",
      upload_url: "https://signed-r2.example/put",
      method: "PUT",
      headers: { "Content-Type": "video/mp4" },
    }),
    completionForId: () => {
      completionAttempts += 1;
      if (completionAttempts === 1) {
        const error = new Error("verification temporarily failed");
        error.response = { status: 503 };
        throw error;
      }
      return success({
        upload_id: "upload-retry",
        status: "COMPLETED",
        public_url: "https://media.example/clip.mp4",
        file_size: 5,
        metadata: { content_type: "video/mp4", duration: 4 },
      });
    },
  });
  const service = await loadService(state);
  let failedUpload;

  try {
    await service.uploadToR2("ORG-1", {
      name: "clip.mp4",
      type: "video/mp4",
      size: 5,
    });
  } catch (error) {
    failedUpload = error;
  }

  assert.deepEqual(failedUpload.pendingR2Finalization, {
    organizationId: "ORG-1",
    uploadId: "upload-retry",
  });
  const result = await service.completeUpload("ORG-1", "upload-retry");
  assert.equal(result.status, "COMPLETED");
  assert.equal(state.putCalls.length, 1, "retrying verification must not repeat the PUT");
});

test("invalid or incomplete session/completion responses fail closed", async () => {
  const invalidSessionState = createState({
    sessionForFile: () => success({
      upload_id: "upload-wrong-type",
      upload_url: "https://signed-r2.example/put",
      method: "PUT",
      headers: { "Content-Type": "image/jpeg" },
    }),
    completionForId: () => assert.fail("completion must not run"),
  });
  const invalidSessionService = await loadService(invalidSessionState);

  await assert.rejects(
    invalidSessionService.uploadToR2("ORG-1", {
      name: "image.png",
      type: "image/png",
      size: 5,
    }),
    /does not match the selected file type/,
  );
  assert.equal(invalidSessionState.putCalls.length, 0);

  const invalidCompletionState = createState({
    sessionForFile: () => success({
      upload_id: "upload-incomplete",
      upload_url: "https://signed-r2.example/put",
      method: "PUT",
      headers: { "Content-Type": "image/png" },
    }),
    completionForId: () => success({
      upload_id: "upload-incomplete",
      status: "CREATED",
      public_url: "https://media.example/incomplete.png",
      metadata: {},
    }),
  });
  const invalidCompletionService = await loadService(invalidCompletionState);

  await assert.rejects(
    invalidCompletionService.uploadToR2("ORG-1", {
      name: "image.png",
      type: "image/png",
      size: 5,
    }),
    /unknown R2 upload status/,
  );
  assert.equal(invalidCompletionState.putCalls.length, 1);
});

test("video completion polls the scoped status endpoint until metadata completes", async () => {
  let polls = 0;
  const state = createState({
    sessionForFile: () => success({
      upload_id: "upload-video",
      upload_url: "https://signed-r2.example/video",
      method: "PUT",
      headers: { "Content-Type": "video/mp4" },
    }),
    completionForId: () => success({ upload_id: "upload-video", status: "PROCESSING" }),
    statusForId: () => {
      polls += 1;
      return polls === 1
        ? success({ upload_id: "upload-video", status: "PROCESSING" })
        : success({
          upload_id: "upload-video",
          status: "COMPLETED",
          public_url: "https://media.example/video.mp4",
          file_size: 4321,
          metadata: {
            content_type: "video/mp4",
            duration: 12,
            width: 1080,
            height: 1920,
            frame_rate: 30,
          },
        });
    },
  });
  const service = await loadService(state);
  const result = await service.uploadToR2("ORG-1", {
    name: "video.mp4",
    type: "video/mp4",
    size: 4321,
  }, {
    polling: { pollIntervalMs: 1, pollIntervalMaxMs: 2, maxPollingDurationMs: 1000 },
  });

  assert.equal(result.status, "COMPLETED");
  assert.equal(result.metadata.frame_rate, 30);
  assert.equal(state.statusCalls.length, 2);
  assert.match(state.statusCalls[0].url, /upload-video\/status\/$/);
  assert.equal(state.putCalls.length, 1);
});

test("polling stops with a safe error for FAILED status", async () => {
  const state = createState({
    sessionForFile: () => success({}),
    completionForId: () => success({ upload_id: "upload-failed", status: "PROCESSING" }),
    statusForId: () => success({
      upload_id: "upload-failed",
      status: "FAILED",
      error: {
        code: "VIDEO_VALIDATION_FAILED",
        message: "The uploaded video could not be validated.",
        retryable: false,
      },
    }),
  });
  const service = await loadService(state);

  await assert.rejects(
    service.pollUntilComplete("ORG-1", "upload-failed", {
      upload_id: "upload-failed",
      status: "PROCESSING",
    }, { pollIntervalMs: 1, maxPollingDurationMs: 100 }),
    (error) => error.uploadStatus === "FAILED" && error.retryable === false,
  );
  assert.equal(state.statusCalls.length, 1);
});

test("polling has a finite deadline", async () => {
  const state = createState({
    sessionForFile: () => success({}),
    completionForId: () => success({ upload_id: "upload-slow", status: "PROCESSING" }),
    statusForId: () => success({ upload_id: "upload-slow", status: "PROCESSING" }),
  });
  const service = await loadService(state);

  await assert.rejects(
    service.pollUntilComplete("ORG-1", "upload-slow", {
      upload_id: "upload-slow",
      status: "PROCESSING",
    }, { pollIntervalMs: 1, pollIntervalMaxMs: 2, maxPollingDurationMs: 8 }),
    /still processing/,
  );
});

test("aborting polling clears its delay and stops future status requests", async () => {
  const state = createState({
    sessionForFile: () => success({}),
    completionForId: () => success({ upload_id: "upload-abort", status: "PROCESSING" }),
    statusForId: () => success({ upload_id: "upload-abort", status: "PROCESSING" }),
  });
  const service = await loadService(state);
  const controller = new AbortController();
  const polling = service.pollUntilComplete("ORG-1", "upload-abort", {
    upload_id: "upload-abort",
    status: "PROCESSING",
  }, { signal: controller.signal, pollIntervalMs: 1000, maxPollingDurationMs: 5000 });

  controller.abort();
  await assert.rejects(polling, { name: "AbortError" });
  assert.equal(state.statusCalls.length, 0);
});
