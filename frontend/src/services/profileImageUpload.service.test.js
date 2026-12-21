import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { webcrypto } from "node:crypto";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const servicePath = path.join(frontendRoot, "src/services/profileImageUpload.service.js");
const formPath = path.join(frontendRoot, "src/components/settings/ProfileForm.jsx");
if (!globalThis.crypto) Object.defineProperty(globalThis, "crypto", { value: webcrypto, configurable: true });

function dataModule(source) {
  return `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
}

async function loadService(state) {
  globalThis.__profileImageUploadTestState = state;
  const nonce = `${Date.now()}-${Math.random()}`;
  const axios = dataModule(`
    const state = globalThis.__profileImageUploadTestState;
    export default {
      create(config) {
        state.clientConfig = config;
        state.r2Client.interceptors = {
          request: { use(interceptor) { state.requestInterceptor = interceptor; } },
        };
        return state.r2Client;
      },
    };
  ` + `\n// ${nonce}`);
  const api = dataModule(`
    export default globalThis.__profileImageUploadTestState.djangoApi;
  ` + `\n// ${nonce}`);
  let source = await readFile(servicePath, "utf8");
  source = source.replace('from "axios"', `from "${axios}"`);
  source = source.replace('from "../api/axios"', `from "${api}"`);
  const module = await import(dataModule(source));
  return Object.assign(module.default, {
    isInvalidProfileUpload: module.isInvalidProfileUpload,
    profileErrorMessage: module.profileErrorMessage,
  });
}

const success = (data) => ({ data: { success: true, data } });

function stateWith({ completion }) {
  const state = {
    djangoCalls: [],
    putCalls: [],
    completionCalls: 0,
    r2Client: {
      async put(url, file, config) {
        const prepared = state.requestInterceptor({
          ...state.clientConfig,
          ...config,
          headers: {
            Authorization: "must-not-reach-r2",
            ...(state.clientConfig?.headers || {}),
            ...(config.headers || {}),
          },
        });
        state.putCalls.push({ url, file, config: prepared });
        prepared.onUploadProgress?.({ loaded: file.size / 2, total: file.size });
        return { status: 200 };
      },
    },
    djangoApi: {
      async post(url, body) {
        state.djangoCalls.push({ url, body });
        if (url.endsWith("/complete/")) {
          state.completionCalls += 1;
          const uploadId = url.split("/").filter(Boolean).at(-2);
          return completion(state.completionCalls, uploadId);
        }
        return success({
          upload_id: "profile-upload-1",
          upload_url: "https://signed-r2.example/put?signature=private",
          method: "PUT",
          headers: { "Content-Type": "image/jpeg" },
        });
      },
    },
  };
  return state;
}

test("profile image upload keeps JWT off R2 and reports actual transfer progress", async () => {
  const state = stateWith({
    completion: (_attempt, uploadId) => success({
      upload_id: uploadId,
      status: "COMPLETED",
      actual_size: 200,
    }),
  });
  const service = await loadService(state);
  const file = {
    name: "avatar.jpg",
    type: "image/jpeg",
    size: 200,
    lastModified: 10,
  };
  const progress = [];
  const stages = [];
  const result = await service.uploadToR2(file, {
    onProgress: (value) => progress.push(value),
    onStageChange: (value) => stages.push(value),
  });

  assert.deepEqual(state.djangoCalls.map(({ url }) => url), [
    "/auth/me/profile-image-upload-sessions/",
    "/auth/me/profile-image-upload-sessions/profile-upload-1/complete/",
  ]);
  assert.deepEqual(state.djangoCalls[0].body, {
    filename: "avatar.jpg",
    content_type: "image/jpeg",
    file_size: 200,
  });
  assert.equal(state.putCalls.length, 1);
  assert.deepEqual(state.putCalls[0].config.headers, { "Content-Type": "image/jpeg" });
  assert.equal("Authorization" in state.putCalls[0].config.headers, false);
  assert.equal("Content-Length" in state.putCalls[0].config.headers, false);
  assert.equal(state.putCalls[0].config.withCredentials, false);
  assert.deepEqual(progress, [50, 100]);
  assert.deepEqual(stages, ["UPLOADING", "VERIFYING"]);
  assert.equal(result.upload_id, "profile-upload-1");
  assert.equal(result.status, "COMPLETED");
});

test("profile image completion retries without retransferring the verified binary", async () => {
  let pending;
  const state = stateWith({
    completion: (attempt, uploadId) => {
      if (attempt === 1) throw new Error("temporary completion network error");
      return success({ upload_id: uploadId, status: "COMPLETED", actual_size: 200 });
    },
  });
  const service = await loadService(state);
  const file = {
    name: "avatar.jpg",
    type: "image/jpeg",
    size: 200,
    lastModified: 10,
  };

  await assert.rejects(
    service.uploadToR2(file, { onSessionChange: (value) => { pending = value; } }),
    /temporary completion network error/,
  );
  assert.equal(pending.binaryUploaded, true);

  const result = await service.uploadToR2(file, {
    pendingSession: pending,
    onSessionChange: (value) => { pending = value; },
  });

  assert.equal(result.status, "COMPLETED");
  assert.equal(state.putCalls.length, 1);
  assert.equal(state.completionCalls, 2);
});

test("an expired cached session starts a fresh upload", async () => {
  const state = stateWith({
    completion: (_attempt, uploadId) => success({ upload_id: uploadId, status: "COMPLETED" }),
  });
  const service = await loadService(state);
  const file = { name: "avatar.jpg", type: "image/jpeg", size: 200, lastModified: 10 };
  const result = await service.uploadToR2(file, {
    pendingSession: {
      upload_id: "expired",
      binaryUploaded: true,
      expires_at: new Date(Date.now() - 1000).toISOString(),
      fileIdentity: { ...file },
    },
  });
  assert.equal(result.upload_id, "profile-upload-1");
  assert.equal(state.putCalls.length, 1);
  assert.equal(state.djangoCalls[0].url, "/auth/me/profile-image-upload-sessions/");
});

test("file content hashes distinguish files with identical attributes", async () => {
  let pending;
  const state = stateWith({
    completion: (attempt, uploadId) => {
      if (attempt === 1) throw new Error("temporary failure");
      return success({ upload_id: uploadId, status: "COMPLETED" });
    },
  });
  const service = await loadService(state);
  const file = (bytes) => ({
    name: "avatar.jpg", type: "image/jpeg", size: 2, lastModified: 10,
    arrayBuffer: async () => Uint8Array.from(bytes).buffer,
  });
  await assert.rejects(service.uploadToR2(file([1, 2]), {
    onSessionChange: (value) => { pending = value; },
  }), /temporary failure/);
  await service.uploadToR2(file([3, 4]), { pendingSession: pending });
  assert.equal(state.putCalls.length, 2);
  assert.equal(state.djangoCalls.filter(({ url }) => !url.endsWith("/complete/")).length, 2);
});

test("identical content can reuse a verified transfer after a network failure", async () => {
  let pending;
  const state = stateWith({
    completion: (attempt, uploadId) => {
      if (attempt === 1) throw new Error("temporary failure");
      return success({ upload_id: uploadId, status: "COMPLETED" });
    },
  });
  const service = await loadService(state);
  const file = () => ({
    name: "avatar.jpg", type: "image/jpeg", size: 2, lastModified: 10,
    arrayBuffer: async () => Uint8Array.from([1, 2]).buffer,
  });
  await assert.rejects(service.uploadToR2(file(), {
    onSessionChange: (value) => { pending = value; },
  }), /temporary failure/);
  await service.uploadToR2(file(), { pendingSession: pending });
  assert.equal(state.putCalls.length, 1);
});

test("profile errors expose safe messages and identify invalid sessions", async () => {
  const service = await loadService(stateWith({}));
  const error = {
    response: { status: 400, data: { errors: { code: "profile_image_upload_invalid" } } },
    config: { url: "https://example.test/?signature=secret", headers: { Authorization: "secret" } },
    message: "secret",
  };
  assert.equal(service.isInvalidProfileUpload(error), true);
  assert.match(service.profileErrorMessage(error, "PROFILE_UPDATE"), /expired or is unavailable/);
  assert.doesNotMatch(service.profileErrorMessage(error, "PROFILE_UPDATE"), /secret|signature|Authorization/);
  assert.doesNotMatch(service.profileErrorMessage(error, "IMAGE_UPLOAD"), /secret|signature|Authorization/);
});

test("profile form retains a local preview and renders upload progress and verification states", async () => {
  const source = await readFile(formPath, "utf8");
  assert.match(source, /URL\.createObjectURL\(file\)/);
  assert.match(source, /LinearProgress[\s\S]*variant="determinate"/);
  assert.match(source, /Verifying profile image/);
  assert.match(source, /Save changes to retry safely/);
});
