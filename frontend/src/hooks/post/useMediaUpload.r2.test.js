import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const frontendRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../..",
);

function dataModule(source) {
  return `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
}

async function importHook(state) {
  globalThis.__r2MediaHookTestState = state;
  const react = dataModule(`
    export const useCallback = (fn) => fn;
    export const useEffect = (fn) => { globalThis.__r2MediaHookTestState.effects.push(fn); };
    export const useRef = (current) => ({ current });
    export const useState = (initial) => [initial, () => {}];
  `);
  const reactHookForm = dataModule(`
    export const useFormContext = () => ({
      watch: () => globalThis.__r2MediaHookTestState.media,
      setValue: (_name, value) => { globalThis.__r2MediaHookTestState.media = value; },
      getValues: () => globalThis.__r2MediaHookTestState.media,
    });
  `);
  const mediaUtils = dataModule(`
    export const createMediaObject = (value) => value;
    export const readImageDimensions = async () => ({ width: 1200, height: 800 });
    export const revokePreviewUrl = () => {};
    export const validateMediaFiles = () => ({ accepted: [], rejected: [] });
  `);
  const cloudinaryService = dataModule(`export default {};`);
  const r2Service = dataModule(`
    export default {
      uploadToR2: (...args) => globalThis.__r2MediaHookTestState.uploadToR2(...args),
      completeUpload: (...args) => globalThis.__r2MediaHookTestState.completeUpload(...args),
    };
  `);
  const provider = dataModule(`export const CREATE_POST_MEDIA_PROVIDER = "R2";`);
  const hookPath = path.join(frontendRoot, "src/hooks/post/useMediaUpload.js");
  let source = await readFile(hookPath, "utf8");
  const replacements = {
    react,
    "react-hook-form": reactHookForm,
    "../../utils/post/media.utils": mediaUtils,
    "../../utils/apiErrorMessage": pathToFileURL(
      path.join(frontendRoot, "src/utils/apiErrorMessage.js"),
    ).href,
    "../../services/postMediaUpload.service": cloudinaryService,
    "../../services/r2PostMediaUpload.service": r2Service,
    "../../constants/postMediaProvider": provider,
  };
  source = source.replace(/(from\s+)(["'])([^"']+)\2/g, (match, prefix, quote, specifier) => (
    `${prefix}${quote}${replacements[specifier] || specifier}${quote}`
  ));
  return (await import(dataModule(source))).default;
}

async function waitFor(predicate) {
  const deadline = Date.now() + 1000;
  while (!predicate()) {
    if (Date.now() >= deadline) throw new Error("Timed out waiting for media state.");
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

test("R2 uploads are per-file, retryable, and guarded against rerender duplicates", async () => {
  let firstResolve;
  const attempts = new Map();
  const state = {
    effects: [],
    media: [
      {
        id: "one",
        name: "one.jpg",
        type: "IMAGE",
        file: { name: "one.jpg", type: "image/jpeg", size: 10 },
        status: "LOCAL",
      },
      {
        id: "two",
        name: "two.jpg",
        type: "IMAGE",
        file: { name: "two.jpg", type: "image/jpeg", size: 12 },
        status: "LOCAL",
      },
    ],
    calls: [],
    uploadToR2(organizationId, file) {
      state.calls.push({ organizationId, file });
      const attempt = (attempts.get(file.name) || 0) + 1;
      attempts.set(file.name, attempt);
      if (file.name === "two.jpg" && attempt === 1) {
        return Promise.reject(new Error("Temporary R2 failure"));
      }
      const completed = {
        upload_id: `verified-${file.name}`,
        public_url: `https://media.example/${file.name}`,
        file_size: file.size,
        metadata: { content_type: file.type, width: 1200, height: 800 },
      };
      if (file.name === "one.jpg") {
        return new Promise((resolve) => { firstResolve = () => resolve(completed); });
      }
      return Promise.resolve(completed);
    },
  };
  const useMediaUpload = await importHook(state);
  const hook = useMediaUpload({
    config: {
      accepted_types: ["image/jpeg"],
      allow_multiple: true,
      max_files: 10,
    },
    organizationId: "ORG-1",
    uploadPolicy: {},
  });

  state.effects[0](); // organization-change effect
  const autoUpload = state.effects[1];
  autoUpload();
  autoUpload(); // React rerender while both requests are still in flight
  assert.equal(state.calls.length, 2);
  await waitFor(() => state.media.find((item) => item.id === "two")?.status === "FAILED");
  firstResolve();
  await waitFor(() => state.media.find((item) => item.id === "one")?.status === "UPLOADED");

  hook.retryUpload("two");
  await waitFor(() => state.media.find((item) => item.id === "two")?.status === "UPLOADED");

  assert.equal(state.calls.filter((call) => call.file.name === "one.jpg").length, 1);
  assert.equal(state.calls.filter((call) => call.file.name === "two.jpg").length, 2);
  assert.equal(state.media.every((item) => item.status === "UPLOADED"), true);
  assert.equal(state.media[0].r2UploadSessionId, "verified-one.jpg");
  assert.equal(state.media[1].uploadError, "");
});

test("unmount aborts an active upload and its completion polling signal", async () => {
  const state = {
    effects: [],
    media: [{
      id: "video",
      name: "video.mp4",
      type: "VIDEO",
      file: { name: "video.mp4", type: "video/mp4", size: 100 },
      status: "LOCAL",
    }],
    signal: null,
    uploadToR2(_organizationId, _file, { signal }) {
      state.signal = signal;
      return new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => {
          const error = new Error("aborted");
          error.name = "AbortError";
          reject(error);
        }, { once: true });
      });
    },
  };
  const useMediaUpload = await importHook(state);
  useMediaUpload({
    config: { accepted_types: ["video/mp4"], allow_multiple: false, max_files: 1 },
    organizationId: "ORG-1",
    uploadPolicy: {},
  });

  state.effects[0]();
  state.effects[1]();
  assert.ok(state.signal);
  const cleanup = state.effects[2]();
  cleanup();

  assert.equal(state.signal.aborted, true);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(state.media[0].status, "UPLOADING");
});

test("concurrent R2 files keep independent byte progress and verify before success", async () => {
  const transfers = new Map();
  const state = {
    effects: [],
    media: ["one.mp4", "two.mp4"].map((name, index) => ({
      id: name,
      name,
      type: "VIDEO",
      file: { name, type: "video/mp4", size: (index + 1) * 100 },
      status: "LOCAL",
    })),
    uploadToR2(_organizationId, file, options) {
      return new Promise((resolve) => {
        transfers.set(file.name, { ...options, resolve, file });
      });
    },
  };
  const useMediaUpload = await importHook(state);
  useMediaUpload({
    config: { accepted_types: ["video/mp4"], allow_multiple: true, max_files: 10 },
    organizationId: "ORG-1",
    uploadPolicy: {},
  });

  state.effects[0]();
  state.effects[1]();
  transfers.get("one.mp4").onProgress(25, 100);
  transfers.get("two.mp4").onProgress(150, 300);

  assert.equal(state.media.find((item) => item.id === "one.mp4").progress, 25);
  assert.equal(state.media.find((item) => item.id === "two.mp4").progress, 50);
  assert.equal(state.media.every((item) => item.status === "UPLOADING"), true);

  const one = transfers.get("one.mp4");
  one.onProgress(100, 100);
  one.onUploaded();
  assert.equal(state.media.find((item) => item.id === "one.mp4").status, "PROCESSING");
  assert.equal(state.media.find((item) => item.id === "one.mp4").uploadStage, "VERIFYING_VIDEO");
  assert.equal(state.media.find((item) => item.id === "two.mp4").status, "UPLOADING");

  one.resolve({
    upload_id: "verified-one",
    public_url: "https://media.example/one.mp4",
    file_size: one.file.size,
    metadata: { content_type: "video/mp4", width: 1080, height: 1920, duration: 10 },
  });
  await waitFor(() => state.media.find((item) => item.id === "one.mp4").status === "UPLOADED");
  assert.equal(state.media.find((item) => item.id === "two.mp4").status, "UPLOADING");

  const two = transfers.get("two.mp4");
  two.onProgress(300, 300);
  two.onUploaded();
  two.resolve({
    upload_id: "verified-two",
    public_url: "https://media.example/two.mp4",
    file_size: two.file.size,
    metadata: { content_type: "video/mp4", width: 1080, height: 1920, duration: 12 },
  });
  await waitFor(() => state.media.find((item) => item.id === "two.mp4").status === "UPLOADED");
  assert.equal(state.media.every((item) => item.status === "UPLOADED"), true);
});

test("retry verification reuses the session without starting another PUT", async () => {
  let uploadAttempts = 0;
  let verificationAttempts = 0;
  const state = {
    effects: [],
    media: [{
      id: "video",
      name: "video.mp4",
      type: "VIDEO",
      file: { name: "video.mp4", type: "video/mp4", size: 100 },
      status: "LOCAL",
    }],
    uploadToR2() {
      uploadAttempts += 1;
      const error = new Error("Verification request timed out");
      error.retryable = true;
      error.pendingR2Finalization = {
        organizationId: "ORG-1",
        uploadId: "existing-session",
      };
      return Promise.reject(error);
    },
    completeUpload() {
      verificationAttempts += 1;
      return Promise.resolve({
        upload_id: "existing-session",
        public_url: "https://media.example/video.mp4",
        file_size: 100,
        metadata: { content_type: "video/mp4", width: 1080, height: 1920, duration: 10 },
      });
    },
  };
  const useMediaUpload = await importHook(state);
  const hook = useMediaUpload({
    config: { accepted_types: ["video/mp4"], allow_multiple: false, max_files: 1 },
    organizationId: "ORG-1",
    uploadPolicy: {},
  });

  state.effects[0]();
  state.effects[1]();
  await waitFor(() => state.media[0].status === "FAILED");
  assert.equal(state.media[0].uploadRetryAction, "VERIFY");

  hook.retryUpload("video");
  await waitFor(() => state.media[0].status === "UPLOADED");
  assert.equal(uploadAttempts, 1);
  assert.equal(verificationAttempts, 1);
});
