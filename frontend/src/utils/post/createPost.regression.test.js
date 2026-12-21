import assert from "node:assert/strict";
import test from "node:test";

import { createPostSchema } from "../../validation/createPost.schema.js";
import { buildCreatePostPayload } from "./createPostPayload.js";
import { isMediaReadyForPost } from "./mediaUploadState.js";
import { toggleContentTypeSelection } from "./contentTypeSelection.js";
import {
  evaluatePlatform,
  getContentTypeStates,
  getPlatformStates,
  retainSelectedAccountIds,
} from "./platformCapability.utils.js";
import { validateMediaFiles } from "./media.utils.js";
import {
  getUploadChunkSize,
  shouldChunkUpload,
} from "./uploadChunking.js";

const validPng = (name = "valid.png") => ({
  id: name,
  name,
  type: "IMAGE",
  mime_type: "image/png",
  width: 1638,
  height: 2048,
  dimensionsPending: false,
  dimensionsError: null,
});

const tallPng = () => ({
  ...validPng("tall.png"),
  width: 1080,
  height: 1920,
});

test("Create Post waits for asynchronous R2 verification before submission", () => {
  assert.equal(isMediaReadyForPost([
    { status: "PROCESSING", r2UploadSessionId: null },
  ]), false);
  assert.equal(isMediaReadyForPost([
    { status: "UPLOADED", r2UploadSessionId: "verified-video" },
  ]), true);
  assert.equal(isMediaReadyForPost([
    { status: "UPLOADED", uploadSessionId: "cloudinary-asset" },
  ]), true);
  assert.equal(isMediaReadyForPost([
    { status: "UPLOADED" },
  ]), false);
});

test("one 9:16 PNG keeps Instagram Story available but not Post", () => {
  const states = getContentTypeStates({
    platform: "INSTAGRAM",
    media: [tallPng()],
  });

  assert.equal(states.find((state) => state.value === "STORY")?.available, true);
  assert.equal(states.find((state) => state.value === "POST")?.available, false);
});

test("content type availability stays specific to each platform capability", () => {
  const instagramTypes = getContentTypeStates({
    platform: "INSTAGRAM",
    media: [tallPng()],
  });
  const facebookTypes = getContentTypeStates({
    platform: "FACEBOOK",
    media: [tallPng()],
  });
  const linkedInTypes = getContentTypeStates({
    platform: "LINKEDIN",
    media: [validPng()],
  });

  assert.equal(instagramTypes.find((item) => item.value === "STORY")?.available, true);
  assert.equal(instagramTypes.find((item) => item.value === "POST")?.available, false);
  assert.equal(facebookTypes.find((item) => item.value === "STORY")?.available, true);
  assert.equal(linkedInTypes.find((item) => item.value === "IMAGE")?.available, true);
  assert.equal(linkedInTypes.some((item) => item.value === "REEL"), false);
});

test("an invalid-ratio image in a multi-image selection disables Instagram", () => {
  const media = [validPng("one.png"), validPng("two.png"), validPng("three.png"), tallPng()];
  assert.equal(evaluatePlatform({ platform: "INSTAGRAM", media }).available, false);
});

test("selected Instagram account is retained and capability returns after invalid media removal", () => {
  const account = { id: "instagram-1", platform: "INSTAGRAM", connected: true, valid: true };
  const invalidMedia = [validPng("valid-one.png"), validPng("valid-two.png"), tallPng()];
  const invalidStates = getPlatformStates({ media: invalidMedia });
  const retained = retainSelectedAccountIds({
    selectedAccountIds: [account.id],
    accounts: [account],
    capabilityMap: new Map(invalidStates.map((state) => [state.platform, state])),
  });

  assert.deepEqual(retained, [account.id]);

  const restoredStates = getPlatformStates({
    media: invalidMedia.filter((item) => item.name !== "tall.png"),
  });
  assert.equal(restoredStates.find((state) => state.platform === "INSTAGRAM")?.available, true);
  assert.deepEqual(
    retainSelectedAccountIds({
      selectedAccountIds: retained,
      accounts: [account],
      capabilityMap: new Map(restoredStates.map((state) => [state.platform, state])),
    }),
    [account.id],
  );
});

test("submit validation rejects selected Instagram with no valid content type", () => {
  const result = createPostSchema.safeParse({
    organization: "org-1",
    platforms: ["INSTAGRAM"],
    social_account_ids: ["instagram-1"],
    platform_content_types: { INSTAGRAM: ["POST"] },
    media: [validPng("valid-one.png"), validPng("valid-two.png"), tallPng()],
    caption: "A test caption",
    ai_prompt: "",
    ai_tone: "PROFESSIONAL",
    ai_length: "MEDIUM",
    ai_include_emoji: true,
    ai_include_hashtags: true,
    ai_include_cta: true,
    publish_type: "DRAFT",
    timezone: "Asia/Kolkata",
  });

  assert.equal(result.success, false);
  assert.ok(result.error.issues.some((issue) => issue.path[0] === "social_account_ids"));
});

test("content type selection toggles without losing other selections", () => {
  const selected = ["POST"];
  const withReel = toggleContentTypeSelection(selected, "REEL");
  const withoutPost = toggleContentTypeSelection(withReel, "POST");

  assert.deepEqual(withReel, ["POST", "REEL"]);
  assert.deepEqual(withoutPost, ["REEL"]);
  assert.deepEqual(toggleContentTypeSelection(["POST", "POST"], "REEL"), ["POST", "REEL"]);
});

test("payload expands platform selections to unique account/content-type targets", () => {
  const payload = buildCreatePostPayload(
    {
      social_account_ids: ["instagram-1", "instagram-2", "instagram-1"],
      platform_content_types: { INSTAGRAM: ["POST", "REEL", "POST"] },
      media: [],
      caption: "Caption",
      publish_type: "DRAFT",
      timezone: "Asia/Kolkata",
    },
    [
      { id: "instagram-1", platform: "INSTAGRAM" },
      { id: "instagram-2", platform: "INSTAGRAM" },
    ],
  );

  assert.deepEqual(payload.targets, [
    { social_account: "instagram-1", content_type: "POST" },
    { social_account: "instagram-1", content_type: "REEL" },
    { social_account: "instagram-2", content_type: "POST" },
    { social_account: "instagram-2", content_type: "REEL" },
  ]);
});

test("Facebook content types expand only to selected Facebook accounts", () => {
  const payload = buildCreatePostPayload(
    {
      social_account_ids: ["facebook-1", "facebook-2", "instagram-1"],
      platform_content_types: {
        FACEBOOK: ["POST", "STORY"],
        INSTAGRAM: ["STORY"],
      },
      media: [],
      caption: "Caption",
      publish_type: "DRAFT",
      timezone: "Asia/Kolkata",
    },
    [
      { id: "facebook-1", platform: "FACEBOOK" },
      { id: "facebook-2", platform: "FACEBOOK" },
      { id: "instagram-1", platform: "INSTAGRAM" },
    ],
  );

  assert.deepEqual(payload.targets, [
    { social_account: "facebook-1", content_type: "POST" },
    { social_account: "facebook-1", content_type: "STORY" },
    { social_account: "facebook-2", content_type: "POST" },
    { social_account: "facebook-2", content_type: "STORY" },
    { social_account: "instagram-1", content_type: "STORY" },
  ]);
});

test("Create Post payload sends multiple verified R2 session IDs without multipart media", () => {
  const payload = buildCreatePostPayload({
    social_account_ids: ["instagram-1"],
    platform_content_types: { INSTAGRAM: ["CAROUSEL"] },
    media: [
      {
        file: { name: "one.jpg" },
        type: "IMAGE",
        status: "UPLOADED",
        uploadOrganizationId: "org-1",
        r2UploadSessionId: "r2-upload-1",
      },
      {
        file: { name: "two.jpg" },
        type: "IMAGE",
        status: "UPLOADED",
        uploadOrganizationId: "org-1",
        r2UploadSessionId: "r2-upload-2",
      },
    ],
    caption: "Carousel",
    publish_type: "DRAFT",
    timezone: "UTC",
  }, [{ id: "instagram-1", platform: "INSTAGRAM" }]);

  assert.deepEqual(payload.r2UploadSessionIds, ["r2-upload-1", "r2-upload-2"]);
  assert.deepEqual(payload.mediaAssetIds, []);
  assert.deepEqual(
    payload.media.map((item) => item.r2_upload_session_id),
    ["r2-upload-1", "r2-upload-2"],
  );
  assert.deepEqual(payload.targets, [
    { social_account: "instagram-1", content_type: "CAROUSEL" },
  ]);
});

test("Create Post payload keeps Cloudinary references and rejects mixed providers", () => {
  const cloudinaryPayload = buildCreatePostPayload({
    media: [{ file: null, type: "IMAGE", uploadSessionId: "cloudinary-1" }],
  });
  assert.deepEqual(cloudinaryPayload.mediaAssetIds, ["cloudinary-1"]);
  assert.deepEqual(cloudinaryPayload.r2UploadSessionIds, []);

  assert.throws(
    () => buildCreatePostPayload({
      media: [
        { uploadSessionId: "cloudinary-1" },
        { r2UploadSessionId: "r2-1" },
      ],
    }),
    /cannot be mixed/,
  );
});

function validCreateForm(overrides = {}) {
  return {
    organization: "org-1",
    platforms: ["INSTAGRAM"],
    social_account_ids: ["instagram-1"],
    platform_content_types: { INSTAGRAM: ["POST", "STORY"] },
    media: [validPng()],
    caption: "A test caption",
    ai_prompt: "",
    ai_tone: "PROFESSIONAL",
    ai_length: "MEDIUM",
    ai_include_emoji: true,
    ai_include_hashtags: true,
    ai_include_cta: true,
    publish_type: "DRAFT",
    timezone: "Asia/Kolkata",
    ...overrides,
  };
}

test("submit validation accepts multiple currently available Instagram content types", () => {
  const result = createPostSchema.safeParse(validCreateForm());

  assert.equal(result.success, true, result.success ? "" : JSON.stringify(result.error.issues));
});

test("submit validation keeps one available content type valid", () => {
  const result = createPostSchema.safeParse(validCreateForm({
    platform_content_types: { INSTAGRAM: ["POST"] },
  }));

  assert.equal(result.success, true, result.success ? "" : JSON.stringify(result.error.issues));
});

test("submit validation rejects each unavailable type and duplicate selections", () => {
  const unsupported = createPostSchema.safeParse(validCreateForm({
    platform_content_types: { INSTAGRAM: ["POST", "REEL"] },
  }));
  const duplicate = createPostSchema.safeParse(validCreateForm({
    platform_content_types: { INSTAGRAM: ["POST", "POST"] },
  }));

  assert.equal(unsupported.success, false);
  assert.equal(duplicate.success, false);
  assert.ok(duplicate.error.issues.some((issue) => /Duplicate content types/.test(issue.message)));
});

const uploadPolicy = {
  image_max_size_bytes: 100_000_000,
  video_max_size_bytes: 1_073_741_824,
};

test("shared picker/drop preflight accepts exact byte limits and rejects one byte over", () => {
  const cases = [
    { type: "image/png", limit: 100_000_000, tooLarge: 100_000_001 },
    { type: "video/mp4", limit: 1_073_741_824, tooLarge: 1_073_741_825 },
  ];

  for (const source of ["file picker", "drag and drop"]) {
    for (const item of cases) {
      const accepted = validateMediaFiles({
        files: [{ name: `at-limit-${item.type}`, type: item.type, size: item.limit }],
        maxFiles: 10,
        acceptedTypes: [item.type],
        uploadPolicy,
      });
      const rejected = validateMediaFiles({
        files: [{ name: `over-limit-${item.type}`, type: item.type, size: item.tooLarge }],
        maxFiles: 10,
        acceptedTypes: [item.type],
        uploadPolicy,
      });

      assert.equal(accepted.accepted.length, 1, `${source}: exact limit should pass`);
      assert.equal(rejected.rejected[0]?.reason, "FILE_TOO_LARGE", `${source}: over limit should fail`);
    }
  }
});

test("100 MB videos continue to use existing Cloudinary chunk settings", () => {
  const chunkThreshold = 20 * 1024 * 1024;
  const configuredChunkSize = 20 * 1024 * 1024;

  assert.equal(shouldChunkUpload(100_000_000, chunkThreshold), true);
  assert.equal(getUploadChunkSize(configuredChunkSize), configuredChunkSize);
});
