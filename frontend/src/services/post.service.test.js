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
const servicePath = path.join(frontendRoot, "src/services/post.service.js");

function dataModule(source) {
  return `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
}

async function loadPostService(state) {
  globalThis.__postServiceTestState = state;
  const moduleNonce = `${Date.now()}-${Math.random()}`;
  const api = dataModule(
    `export default globalThis.__postServiceTestState.api;\n// ${moduleNonce}`,
  );
  const createPostData = dataModule(`export const CREATE_POST = {};`);
  let source = await readFile(servicePath, "utf8");
  source = source.replace('from "../api/axios"', `from "${api}"`);
  source = source.replace('from "../data/post"', `from "${createPostData}"`);
  return (await import(dataModule(source))).default;
}

test("Create Post sends R2 session IDs in the backend contract field", async () => {
  const state = { calls: [] };
  state.api = {
    async post(...args) {
      state.calls.push(args);
      return { data: { success: true } };
    },
  };
  const service = await loadPostService(state);

  await service.createPost("ORG-1", {
    targets: [
      { social_account: "account-1", content_type: "CAROUSEL" },
    ],
    caption: "Carousel caption",
    publish_type: "DRAFT",
    timezone: "Asia/Kolkata",
    mediaAssetIds: [],
    r2UploadSessionIds: ["upload-1", "upload-2"],
    media: [
      { media_type: "IMAGE", r2_upload_session_id: "upload-1" },
      { media_type: "IMAGE", r2_upload_session_id: "upload-2" },
    ],
  });

  const [url, body, options] = state.calls[0];
  assert.equal(url, "/posts/organizations/ORG-1/");
  assert.equal(body.get("r2_upload_session_ids"), JSON.stringify(["upload-1", "upload-2"]));
  assert.equal(body.get("media_asset_ids"), null);
  assert.equal(body.get("media[0]file"), null);
  assert.equal(body.get("targets[0]social_account"), "account-1");
  assert.equal(body.get("targets[0]content_type"), "CAROUSEL");
  assert.equal(body.get("caption"), "Carousel caption");
  assert.equal(body.get("publish_type"), "DRAFT");
  assert.equal(options.headers, undefined);
});

test("Cloudinary upload-session post payload remains supported", async () => {
  const state = { calls: [] };
  state.api = {
    async post(...args) {
      state.calls.push(args);
      return { data: { success: true } };
    },
  };
  const service = await loadPostService(state);

  await service.createPost("ORG-1", {
    targets: [],
    caption: "Legacy Cloudinary post",
    publish_type: "DRAFT",
    timezone: "UTC",
    mediaAssetIds: ["cloudinary-asset-1"],
    r2UploadSessionIds: [],
    media: [{ media_type: "IMAGE", upload_session_id: "cloudinary-asset-1" }],
  });

  const body = state.calls[0][1];
  assert.equal(body.get("media_asset_ids"), JSON.stringify(["cloudinary-asset-1"]));
  assert.equal(body.get("r2_upload_session_ids"), null);
});

test("Create Post refuses mixed Cloudinary and R2 upload IDs", async () => {
  const state = { calls: [], api: { post() { state.calls.push(true); } } };
  const service = await loadPostService(state);

  await assert.rejects(
    service.createPost("ORG-1", {
      targets: [],
      media: [],
      mediaAssetIds: ["cloudinary-1"],
      r2UploadSessionIds: ["r2-1"],
    }),
    /cannot be mixed/,
  );
  assert.equal(state.calls.length, 0);
});
