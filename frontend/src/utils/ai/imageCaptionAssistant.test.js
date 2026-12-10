import assert from "node:assert/strict";
import { File } from "node:buffer";
import test from "node:test";

import { postImageCaptionTurn } from "../../services/imageCaptionAssistantRequest.js";
import {
  AI_CHAT_MAX_HISTORY_MESSAGES,
  AI_IMAGE_MAX_BYTES,
  AI_IMAGE_MAX_COUNT,
  AI_IMAGE_MAX_TOTAL_BYTES,
  buildCaptionResultSections,
  buildConversationHistory,
  buildImageCaptionFormData,
  buildImageCaptionMessage,
  captureCaptionPreferences,
  claimCaptionRequest,
  canSubmitCaptionRequest,
  createCaptionIdempotencyKey,
  createImageCaptionInitialState,
  createCaptionImageRecord,
  decodeCaptionText,
  describeExtractedInfo,
  formatCaptionForCreatePost,
  getVisibleCaptionWarnings,
  getChangedCaptionPreferences,
  imageCaptionAssistantReducer,
  releaseCaptionRequest,
  resolveEffectiveHashtagCount,
  revokePreviewUrl,
  revokeImagePreviewUrls,
  validateImageSelection,
  validateImageFile,
} from "./imageCaptionAssistant.js";

function imageFile({ type = "image/jpeg", size = 1024, name = "poster.jpg" } = {}) {
  return new File([new Uint8Array(size)], name, { type });
}

function imageRecord(id, options = {}) {
  const file = options.file || imageFile(options);
  return createCaptionImageRecord({
    id,
    file,
    previewUrl: options.previewUrl || `blob:${id}`,
  });
}

test("image validation matches backend raw size, format, pixel and dimension limits", () => {
  const belowLimit = validateImageFile(imageFile({ size: AI_IMAGE_MAX_BYTES - 1 }));
  const atLimit = validateImageFile(imageFile({ size: AI_IMAGE_MAX_BYTES }));

  assert.equal(belowLimit.valid, true);
  assert.equal(atLimit.valid, true);
  assert.equal(validateImageFile(imageFile({ size: AI_IMAGE_MAX_BYTES + 1 })).valid, false);
  assert.equal(validateImageFile(imageFile({ type: "image/gif" })).valid, false);
  assert.equal(validateImageFile(imageFile({ type: "image/png" }), { width: 8_000, height: 2_500 }).valid, true);
  assert.equal(validateImageFile(imageFile(), { width: 8_001, height: 1 }).valid, false);
  assert.equal(validateImageFile(imageFile(), { width: 5_000, height: 4_001 }).valid, false);
  assert.equal(validateImageFile(imageFile(), { width: 5_000, height: 4_000 }).valid, true);
});

test("carousel selection validates supported formats, per-image limits, aggregate size and count", () => {
  const validFiles = [
    { name: "one.jpg", type: "image/jpeg", size: AI_IMAGE_MAX_BYTES, lastModified: 1 },
    { name: "two.webp", type: "image/webp", size: AI_IMAGE_MAX_BYTES, lastModified: 2 },
  ];
  assert.equal(validateImageSelection(validFiles).valid, true);
  assert.equal(AI_IMAGE_MAX_COUNT, 10);
  assert.equal(AI_IMAGE_MAX_TOTAL_BYTES, 300 * 1024 * 1024);
  for (const count of [1, 5, 10]) {
    const files = Array.from({ length: count }, (_, index) => ({
      name: `slide-${index}.jpg`,
      type: "image/jpeg",
      size: index === 0 ? AI_IMAGE_MAX_BYTES : 1,
      lastModified: index,
    }));
    assert.equal(validateImageSelection(files).valid, true);
  }
  assert.equal(validateImageSelection(Array.from({ length: 10 }, (_, index) => ({
    name: `maximum-${index}.jpg`,
    type: "image/jpeg",
    size: AI_IMAGE_MAX_BYTES,
    lastModified: index,
  }))).valid, true);
  assert.equal(validateImageSelection([
    { name: "large.png", type: "image/png", size: AI_IMAGE_MAX_BYTES + 1 },
  ]).valid, false);
  assert.equal(validateImageSelection([
    { name: "unsupported.gif", type: "image/gif", size: 100 },
  ]).valid, false);
  assert.equal(validateImageSelection(Array.from({ length: 11 }, (_, index) => ({
    name: `slide-${index}.jpg`, type: "image/jpeg", size: 1, lastModified: index,
  }))).valid, false);
});

test("carousel selection rejects duplicate files instead of silently dropping them", () => {
  const existing = [imageRecord("existing", {
    file: { name: "slide.jpg", type: "image/jpeg", size: 100, lastModified: 42 },
  })];

  const result = validateImageSelection([
    { name: "slide.jpg", type: "image/jpeg", size: 100, lastModified: 42 },
  ], existing);

  assert.equal(result.valid, false);
  assert.match(result.error, /already selected/);
});

test("caption result sections use the exact heading and keep hashtags last", () => {
  const sections = buildCaptionResultSections({
    caption: "Keep this caption exactly as returned.",
    extracted_info: { product_or_service: "Premium headphones" },
    warnings: ["The image is blurry; the small print may be unclear."],
    hashtags: ["#Audio", "#Music"],
  });

  assert.deepEqual(sections.map(({ label }) => label || "Warnings"), [
    "Generated Caption",
    "Extracted Poster Information",
    "Warnings",
    "Hashtags",
  ]);
  assert.deepEqual(sections[1].groups, [{
    heading: "",
    items: [{ label: "Product or service", value: "Premium headphones", source: "poster" }],
  }]);
  assert.equal(sections.at(-1).type, "hashtags");
  assert.equal(sections[0].value, "Keep this caption exactly as returned.");
});

test("extracted information displays only populated non-placeholder fields", () => {
  assert.deepEqual(describeExtractedInfo({
    brand: null,
    product_or_service: " Premium   wireless headphones ",
    features: ["Stylish design", "", "not provided"],
    price: "Not provided in the source text.",
    offers: [],
    address: "Unknown",
    contact: "9876543210",
    event_venue: "   ",
  }), [
    { label: "Product or service", value: "Premium wireless headphones", source: "poster" },
    { label: "Features", value: "Stylish design", source: "poster" },
    { label: "Contact", value: "9876543210", source: "poster" },
  ]);
});

test("HTML entities and encoded whitespace decode once into safe display text", () => {
  assert.equal(
    decodeCaptionText("&#x53;ale&#x20;today &amp; tomorrow"),
    "Sale today & tomorrow",
  );
  assert.equal(decodeCaptionText("&amp;#x70;"), "&#x70;");
  assert.equal(decodeCaptionText("<b>keep as text</b>"), "<b>keep as text</b>");
  assert.deepEqual(describeExtractedInfo({
    product_or_service: "&#x20;Premium&#x20;wireless&#x20;headphones&#x20;",
  }), [{ label: "Product or service", value: "Premium wireless headphones", source: "poster" }]);
});

test("hexadecimal Tamil entities decode individually and in mixed text", () => {
  assert.equal(decodeCaptionText("&#xB95;ோடீஸ்வரன் ஜவல்லர்ஸ்"), "கோடீஸ்வரன் ஜவல்லர்ஸ்");
  assert.equal(decodeCaptionText("&#xBA4;ங்கம் | வெள்ளி"), "தங்கம் | வெள்ளி");
  assert.equal(
    decodeCaptionText("Brand &#xB95;ோடீஸ்வரன் | &#xBA4;ங்கம் | English"),
    "Brand கோடீஸ்வரன் | தங்கம் | English",
  );
  assert.equal(decodeCaptionText("&#x39;16 BIS Hallmarked Jewellery"), "916 BIS Hallmarked Jewellery");
});

test("hexadecimal entities accept uppercase X and preserve all valid Unicode", () => {
  assert.equal(decodeCaptionText("&#XB95;"), "க");
  assert.equal(decodeCaptionText("Offer &#x1F600; today"), "Offer 😀 today");
  assert.equal(
    describeExtractedInfo({ brand: "&#xB95;ோடீஸ்வரன் ஜவல்லர்ஸ்" })[0].value,
    "கோடீஸ்வரன் ஜவல்லர்ஸ்",
  );
});

test("decimal and common named entities remain supported", () => {
  assert.equal(decodeCaptionText("&#2325; jewellery"), "क jewellery");
  assert.equal(decodeCaptionText("&#160;Tamil&#160;text&#160;"), " Tamil text ");
  assert.equal(
    decodeCaptionText("&amp; &lt; &gt; &quot;quoted&quot; &apos;value&apos; &nbsp;"),
    "& < > \"quoted\" 'value'  ",
  );
});

test("invalid and out-of-range numeric entities are preserved safely", () => {
  for (const entity of ["&#xZZ;", "&#x;", "&#x110000;", "&#xD800;", "&#0;"]) {
    assert.equal(decodeCaptionText(entity), entity);
  }
});

test("Tamil normalization collapses encoded spaces without altering script text", () => {
  assert.deepEqual(describeExtractedInfo({
    product_or_service: "&#x20; &#xB95;ோடீஸ்வரன்   ஜவல்லர்ஸ் &#x20;",
    offers: ["&#xBA4;ங்கம் | வெள்ளி"],
  }), [
    { label: "Product or service", value: "கோடீஸ்வரன் ஜவல்லர்ஸ்", source: "poster" },
    { label: "Offers", value: "தங்கம் | வெள்ளி", source: "poster" },
  ]);
});

test("dynamic poster sections render Gemini headings and labels without fixed categories", () => {
  const result = {
    caption: "Recruitment is open.",
    hashtags: ["#Careers"],
    extracted_info: {
      category: "job_vacancy",
      sections: [{
        heading: "Job Details",
        items: [
          { label: "Vacancies", value: "30", source: "poster" },
          { label: "Educational Qualification", value: "Any Degree", source: "poster" },
          { label: "Not specified", value: "Unknown", source: "poster" },
        ],
      }],
      brand: null,
      features: [],
    },
  };
  const sections = buildCaptionResultSections(result);

  assert.equal(sections[1].label, "Extracted Poster Information");
  assert.equal(sections[1].category, "Job Vacancy");
  assert.deepEqual(sections[1].groups, [{
    heading: "Job Details",
    items: [
      { label: "Vacancies", value: "30" },
      { label: "Educational Qualification", value: "Any Degree" },
    ],
  }]);
  assert.equal(sections.at(-1).type, "hashtags");
});

test("prompt-sourced facts are displayed separately from poster-extracted information", () => {
  const sections = buildCaptionResultSections({
    caption: "A Diwali greeting.",
    hashtags: ["#Diwali"],
    extracted_info: {
      category: "festival_greeting",
      sections: [{
        heading: "Greeting Details",
        items: [{ label: "Festival", value: "Diwali", source: "prompt" }],
      }],
    },
  });

  assert.equal(sections.some((section) => section.type === "extracted_info"), false);
  assert.equal(sections[1].type, "prompt_info");
  assert.equal(sections[1].label, "Information from Prompt");
  assert.equal(sections[1].groups[0].items[0].value, "Diwali");
  assert.equal(sections.at(-1).type, "hashtags");
});

test("missing-information notices are hidden while material warnings remain", () => {
  assert.deepEqual(getVisibleCaptionWarnings([
    "Brand name, price, and exact contact details were not provided in the source text.",
    "The poster contains conflicting event dates.",
    "The small text is blurry and may be inaccurate.",
  ]), [
    "The poster contains conflicting event dates.",
    "The small text is blurry and may be inaccurate.",
  ]);
});

test("caption submission allows image-only and prompt-only but blocks empty or invalid input", () => {
  const file = imageFile();

  assert.equal(canSubmitCaptionRequest({ imageFile: file, imageReady: true, message: "", loading: false }), true);
  assert.equal(canSubmitCaptionRequest({ imageFile: null, imageReady: false, message: "A Reel script", loading: false }), true);
  assert.equal(canSubmitCaptionRequest({ imageFile: null, imageReady: false, message: " \n ", loading: false }), false);
  assert.equal(canSubmitCaptionRequest({ imageFile: file, imageReady: false, message: "A prompt", loading: false }), false);
  assert.equal(canSubmitCaptionRequest({ imageFile: null, imageReady: false, message: "A prompt", loading: true }), false);
});

test("follow-up eligibility accepts a prompt or changed preference only when a result exists", () => {
  const file = imageFile();
  const base = {
    imageFile: file,
    imageReady: true,
    message: "",
    loading: false,
    hasPreviousResult: true,
  };

  assert.equal(canSubmitCaptionRequest(base), false);
  assert.equal(canSubmitCaptionRequest({ ...base, hasPreferenceChanges: true }), true);
  assert.equal(canSubmitCaptionRequest({ ...base, message: "Refine the caption." }), true);
  assert.equal(canSubmitCaptionRequest({ ...base, hasPreferenceChanges: true, loading: true }), false);
  assert.equal(canSubmitCaptionRequest({ ...base, hasPreferenceChanges: true, requestInFlight: true }), false);
  assert.equal(canSubmitCaptionRequest({ ...base, hasPreferenceChanges: true, requestLimitReached: true }), false);
  assert.equal(canSubmitCaptionRequest({ ...base, hasPreferenceChanges: true, hasPreviousResult: false, imageFile: null }), false);
});

test("each of the five preferences is diffed against the last applied snapshot", () => {
  const baseline = captureCaptionPreferences(createImageCaptionInitialState());
  assert.deepEqual(getChangedCaptionPreferences({ ...baseline }, baseline), {});

  const changes = [
    ["tone", "FRIENDLY"],
    ["length", "LONG"],
    ["hashtagPreference", "BROAD_REACH"],
    ["hashtagCount", 7],
    ["includeEmoji", false],
  ];
  for (const [field, value] of changes) {
    assert.deepEqual(
      getChangedCaptionPreferences({ ...baseline, [field]: value }, baseline),
      { [field]: value },
    );
  }
});

test("effective hashtag count honors clear prompt overrides and preserves applied overrides", () => {
  const baseline = { hashtagCount: 5 };
  const resolve = (overrides = {}) => resolveEffectiveHashtagCount({
    message: "",
    selectedCount: 5,
    previouslyAppliedPreferences: baseline,
    previouslyAppliedCount: 5,
    maxCount: 30,
    ...overrides,
  });

  assert.deepEqual(resolve({ message: "Generate exactly 7 hashtags." }), { count: 7, explicit: true });
  assert.deepEqual(resolve({ message: "change the hashtag count to 5", selectedCount: 10 }), { count: 5, explicit: true });
  assert.deepEqual(resolve({ message: "update the hashtag count to 7", selectedCount: 10 }), { count: 7, explicit: true });
  assert.deepEqual(resolve({ message: "set hashtag count to eight", selectedCount: 10 }), { count: 8, explicit: true });
  assert.deepEqual(resolve({ message: "change hashtags to 6", selectedCount: 10 }), { count: 6, explicit: true });
  assert.deepEqual(resolve({ message: "make the hashtag count five", selectedCount: 10 }), { count: 5, explicit: true });
  assert.deepEqual(resolve({ message: "change the hashtag count to twenty-one", selectedCount: 10 }), { count: 21, explicit: true });
  assert.deepEqual(resolve({ message: "I want exactly 7 hashtags." }), { count: 7, explicit: true });
  assert.deepEqual(resolve({ message: "I want exactly seven hashtags." }), { count: 7, explicit: true });
  assert.deepEqual(resolve({ message: "I want exactly twenty-one hashtags." }), { count: 21, explicit: true });
  assert.deepEqual(resolve({ message: "Exactly 7 hashtags, please." }), { count: 7, explicit: true });
  assert.deepEqual(resolve({ selectedCount: 10 }), { count: 10, explicit: false });
  assert.deepEqual(resolve({ previouslyAppliedCount: 7 }), { count: 7, explicit: false });
  assert.deepEqual(resolve({ message: "Generate exactly 7 hashtags.", selectedCount: 10 }), { count: 7, explicit: true });
  assert.deepEqual(resolve({
    message: "Make the caption longer for our 5 year anniversary.",
    selectedCount: 10,
    previouslyAppliedCount: 10,
  }), { count: 10, explicit: false });
  assert.deepEqual(resolve({
    message: "Change the caption to 5 short lines.",
    selectedCount: 10,
    previouslyAppliedCount: 10,
  }), { count: 10, explicit: false });
  assert.match(resolve({ message: "Maybe 7 hashtags" }).error, /one clear hashtag count/);
  assert.match(resolve({ message: "Generate 7 hashtags and exactly 5 hashtags" }).error, /one clear hashtag count/);
  assert.match(resolve({ message: "change hashtag count to 5 or 7" }).error, /one clear hashtag count/);
  assert.match(resolve({ message: "Generate exactly 31 hashtags" }).error, /between 1 and 30/);
  assert.match(resolve({ message: "Generate exactly thirty-one hashtags" }).error, /between 1 and 30/);
  assert.match(resolve({ message: "Generate zero hashtags" }).error, /between 1 and 30/);
  assert.match(resolve({ message: "change the hashtag count to 31" }).error, /between 1 and 30/);
  assert.match(resolve({ message: "change the hashtag count" }).error, /one clear hashtag count/);
  assert.deepEqual(resolve({ message: "Don't generate exactly 7 hashtags." }), { count: 5, explicit: false });
  assert.deepEqual(resolve({ message: "Don't change the hashtag count to 7." }), { count: 5, explicit: false });
});

test("settings-only follow-up sends only changed preferences as a synthetic request", () => {
  const message = buildImageCaptionMessage({
    message: "",
    tone: "FRIENDLY",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "RELEVANT",
    isFollowUp: true,
    changedPreferences: { tone: "FRIENDLY" },
  });

  assert.match(message, /Apply only the following changed preferences/);
  assert.match(message, /Tone: friendly/);
  assert.doesNotMatch(message, /Caption length|Emoji preference|Hashtag preference|Hashtag count/);
});

test("each changed preference produces only its own settings directive", () => {
  const cases = [
    [{ tone: "FRIENDLY" }, /Tone: friendly/, "Tone:"],
    [{ length: "LONG" }, /Caption length: long/, "Caption length:"],
    [{ includeEmoji: false }, /Emoji preference: avoid/, "Emoji preference:"],
    [{ hashtagPreference: "BROAD_REACH" }, /Hashtag preference: broad reach/, "Hashtag preference:"],
    [{ hashtagCount: 7 }, /Hashtag count: exactly 7/, "Hashtag count:"],
  ];

  const preferencePrefixes = [
    "Tone:", "Caption length:", "Emoji preference:", "Hashtag preference:", "Hashtag count:",
  ];
  for (const [changedPreferences, expected, expectedPrefix] of cases) {
    const message = buildImageCaptionMessage({
      message: "",
      tone: "PROFESSIONAL",
      length: "MEDIUM",
      includeEmoji: true,
      hashtagPreference: "RELEVANT",
      isFollowUp: true,
      changedPreferences,
    });
    assert.match(message, expected);
    assert.equal((message.match(/Changed UI preferences/g) || []).length, 1);
    for (const prefix of preferencePrefixes) {
      if (prefix === expectedPrefix) assert.ok(message.includes(prefix));
      else assert.equal(message.includes(prefix), false);
    }
  }
});

test("follow-up message gives user text priority and includes only changed preference directives", () => {
  const message = buildImageCaptionMessage({
    message: "Keep the caption professional and generate exactly 7 hashtags.",
    tone: "FRIENDLY",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "BROAD_REACH",
    isFollowUp: true,
    changedPreferences: { tone: "FRIENDLY", hashtagPreference: "BROAD_REACH" },
  });

  assert.match(message, /Latest user follow-up \(highest priority\)/);
  assert.match(message, /Keep the caption professional and generate exactly 7 hashtags/);
  assert.match(message, /Changed UI preferences \(lower priority/);
  assert.match(message, /Tone: friendly/);
  assert.match(message, /Hashtag preference: broad reach/);
  assert.doesNotMatch(message, /Caption length|Emoji preference|Hashtag count/);
});

test("successful settings snapshot advances only after an applied result", () => {
  const originalPreferences = captureCaptionPreferences(createImageCaptionInitialState());
  const priorResult = { caption: "Original", hashtags: ["#one"], extracted_info: {} };
  let state = imageCaptionAssistantReducer(createImageCaptionInitialState(), {
    type: "request-succeeded",
    turn: { requestMessage: "Initial", result: priorResult },
    appliedPreferences: originalPreferences,
    effectiveHashtagCount: 5,
  });

  const attemptedPreferences = { ...originalPreferences, tone: "FRIENDLY" };
  state = imageCaptionAssistantReducer(state, {
    type: "set-field", field: "tone", value: "FRIENDLY",
  });
  state = imageCaptionAssistantReducer(state, { type: "request-started" });
  state = imageCaptionAssistantReducer(state, {
    type: "set-field", field: "length", value: "LONG",
  });
  state = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: { requestMessage: "Friendly tone", result: { ...priorResult, caption: "Friendly" } },
    appliedPreferences: attemptedPreferences,
    effectiveHashtagCount: 5,
  });

  assert.deepEqual(state.appliedPreferences, attemptedPreferences);
  assert.deepEqual(
    getChangedCaptionPreferences(captureCaptionPreferences(state), state.appliedPreferences),
    { length: "LONG" },
  );

  const retryImage = imageFile({ name: "retry-original.jpg" });
  const retryHistory = [{ role: "user", content: "Prior request" }, { role: "assistant", content: "Prior answer" }];
  const failedAttempt = {
    rawMessage: "Set the count to seven",
    requestMessage: "Latest follow-up with settings",
    imageFile: retryImage,
    messages: retryHistory,
    hashtagCount: 7,
    previousResult: priorResult,
  };
  state = imageCaptionAssistantReducer(state, { type: "request-started" });
  state = imageCaptionAssistantReducer(state, {
    type: "request-failed", error: "Temporary failure", message: "", retryRequest: failedAttempt,
  });
  assert.deepEqual(state.appliedPreferences, attemptedPreferences);
  assert.equal(state.retryRequest, failedAttempt);
  assert.equal(state.retryRequest.hashtagCount, 7);
  assert.equal(state.retryRequest.imageFile, retryImage);
  assert.equal(state.retryRequest.messages, retryHistory);
  assert.equal(state.retryRequest.previousResult, priorResult);
  state = imageCaptionAssistantReducer(state, {
    type: "set-field", field: "tone", value: "CASUAL",
  });
  assert.equal(state.retryRequest, failedAttempt);

  const clarified = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: {
      requestMessage: "Clarify",
      result: { ...state.currentResult, clarification_required: true, clarification_question: "Which tone?" },
    },
    appliedPreferences: captureCaptionPreferences(state),
    effectiveHashtagCount: 10,
  });
  assert.deepEqual(clarified.appliedPreferences, attemptedPreferences);
  assert.equal(clarified.appliedHashtagCount, 5);
});

test("request lock rejects rapid duplicate submissions and stale release tokens", () => {
  const lock = { current: null };
  assert.equal(claimCaptionRequest(lock, 1), true);
  assert.equal(claimCaptionRequest(lock, 2), false);
  assert.equal(releaseCaptionRequest(lock, 2), false);
  assert.equal(lock.current, 1);
  assert.equal(releaseCaptionRequest(lock, 1), true);
  assert.equal(claimCaptionRequest(lock, 2), true);
});

test("secure caption request keys are new for distinct logical submissions", () => {
  const issued = ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"];
  let index = 0;
  const cryptoSource = { randomUUID: () => issued[index++] };

  const firstSubmission = createCaptionIdempotencyKey(cryptoSource);
  const secondSubmission = createCaptionIdempotencyKey(cryptoSource);

  assert.equal(firstSubmission, issued[0]);
  assert.equal(secondSubmission, issued[1]);
  assert.notEqual(firstSubmission, secondSubmission);
});

test("caption request key fallback creates a UUID-shaped value using secure randomness", () => {
  const cryptoSource = { getRandomValues: (value) => value.fill(0) };

  const key = createCaptionIdempotencyKey(cryptoSource);

  assert.match(key, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-8[0-9a-f]{3}-[0-9a-f]{12}$/);
});

test("adding and replacing carousel images resets image-specific conversation state", () => {
  let state = imageCaptionAssistantReducer(createImageCaptionInitialState(), { type: "open" });
  const firstFile = imageFile({ name: "first.jpg" });
  state = imageCaptionAssistantReducer(state, {
    type: "images-selected",
    images: [imageRecord("first", { file: firstFile, previewUrl: "blob:first" })],
    replace: true,
  });
  state = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: { displayMessage: "Describe it", requestMessage: "Describe it", result: { caption: "Caption", hashtags: [] } },
  });

  const replacementFile = imageFile({ name: "replacement.png", type: "image/png" });
  state = imageCaptionAssistantReducer(state, {
    type: "images-selected",
    images: [imageRecord("replacement", { file: replacementFile, previewUrl: "blob:replacement" })],
    replace: true,
  });

  assert.equal(state.images[0].file, replacementFile);
  assert.equal(state.images[0].previewUrl, "blob:replacement");
  assert.equal(state.images[0].ready, false);
  assert.deepEqual(state.conversation, []);
});

test("carousel preview state removes and reorders stable image records and updates slide order", () => {
  const first = imageRecord("first", { file: imageFile({ name: "first.jpg" }) });
  const second = imageRecord("second", { file: imageFile({ name: "second.png", type: "image/png" }) });
  let state = imageCaptionAssistantReducer(createImageCaptionInitialState(), {
    type: "images-selected",
    images: [first, second],
    replace: true,
  });
  state = imageCaptionAssistantReducer(state, { type: "image-reordered", from: 0, to: 1 });
  assert.deepEqual(state.images.map(({ id }) => id), ["second", "first"]);
  state = imageCaptionAssistantReducer(state, { type: "image-removed", id: "second" });
  assert.deepEqual(state.images.map(({ id }) => id), ["first"]);
});

test("closing the popup resets temporary image, preview, preferences and history", () => {
  let state = imageCaptionAssistantReducer(createImageCaptionInitialState(), { type: "open" });
  state = imageCaptionAssistantReducer(state, {
    type: "images-selected",
    images: [imageRecord("preview", { file: imageFile(), previewUrl: "blob:preview" })],
    replace: true,
  });
  state = imageCaptionAssistantReducer(state, { type: "set-field", field: "prompt", value: "Follow up" });
  state = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: { displayMessage: "First", requestMessage: "First", result: { caption: "Caption", hashtags: ["#tag"] } },
  });
  state = imageCaptionAssistantReducer(state, { type: "close" });

  assert.deepEqual(state, createImageCaptionInitialState());
});

test("clarification keeps the current structured result for the next edit", () => {
  const currentResult = { caption: "Keep this", hashtags: ["#same"] };
  let state = imageCaptionAssistantReducer(createImageCaptionInitialState(), { type: "open" });
  state = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: { requestMessage: "Initial", result: currentResult },
  });
  state = imageCaptionAssistantReducer(state, {
    type: "request-succeeded",
    turn: {
      requestMessage: "Change price",
      result: {
        ...currentResult,
        clarification_required: true,
        clarification_question: "Which price?",
      },
    },
  });

  assert.equal(state.currentResult, currentResult);
  assert.equal(state.conversation.length, 2);
  assert.match(buildConversationHistory(state.conversation)[3].content, /Which price\?/);
});

test("preview URL cleanup invokes revokeObjectURL for replaced and closed previews", () => {
  const revoked = [];
  revokePreviewUrl("blob:temporary", (url) => revoked.push(url));
  revokePreviewUrl("", (url) => revoked.push(url));
  assert.deepEqual(revoked, ["blob:temporary"]);

  const carouselRevoked = [];
  revokeImagePreviewUrls([
    imageRecord("first", { previewUrl: "blob:first" }),
    imageRecord("second", { previewUrl: "blob:second" }),
  ], (url) => carouselRevoked.push(url));
  assert.deepEqual(carouselRevoked, ["blob:first", "blob:second"]);
});

test("preference message carries tone, length, emoji and hashtag style", () => {
  const message = buildImageCaptionMessage({
    message: "Focus on the weekend offer",
    tone: "FRIENDLY",
    length: "SHORT",
    includeEmoji: false,
    hashtagPreference: "BRAND_FOCUSED",
  });

  assert.match(message, /weekend offer/);
  assert.match(message, /Tone: friendly/);
  assert.match(message, /Caption length: short/);
  assert.match(message, /Emoji: avoid/);
  assert.match(message, /Hashtag preference: brand focused/);
});

test("prompt-only message does not use the image-analysis fallback", () => {
  assert.equal(buildImageCaptionMessage({
    message: "Create a caption from this Reel script.",
    tone: "PROFESSIONAL",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "RELEVANT",
    hasImage: false,
  }).startsWith("Create a caption from this Reel script."), true);
  assert.equal(buildImageCaptionMessage({
    message: "",
    tone: "PROFESSIONAL",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "RELEVANT",
    hasImage: false,
  }), "");
});

test("follow-up history serializes alternating user and assistant messages", () => {
  const history = buildConversationHistory([{
    requestMessage: "First prompt with preferences",
    result: { caption: "First caption", hashtags: ["#one", "#two"] },
  }]);

  assert.deepEqual(history, [
    { role: "user", content: "First prompt with preferences" },
    { role: "assistant", content: "Caption: First caption\nHashtags: #one #two" },
  ]);
  assert.equal(history.length <= AI_CHAT_MAX_HISTORY_MESSAGES, true);
});

test("history above the backend limit trims oldest complete turns and retains the latest result", () => {
  const conversation = Array.from({ length: 9 }, (_, index) => ({
    requestMessage: `Earlier request ${index}`,
    result: {
      caption: `Earlier caption ${index}`,
      hashtags: [`#tag${index}`],
    },
  }));
  const history = buildConversationHistory(conversation);

  assert.equal(history.length, AI_CHAT_MAX_HISTORY_MESSAGES);
  assert.deepEqual(history.slice(0, 2), [
    { role: "user", content: "Earlier request 3" },
    { role: "assistant", content: "Caption: Earlier caption 3\nHashtags: #tag3" },
  ]);
  assert.deepEqual(history.slice(-2), [
    { role: "user", content: "Earlier request 8" },
    { role: "assistant", content: "Caption: Earlier caption 8\nHashtags: #tag8" },
  ]);
  assert.deepEqual(
    history.map(({ role }) => role),
    Array.from({ length: 6 }, () => ["user", "assistant"]).flat(),
  );

  const originalImage = imageFile({ name: "original-poster.jpg" });
  const latestStructuredResult = {
    caption: "Latest successful caption",
    hashtags: ["#one", "#two"],
    extracted_info: { address: "Chennai" },
    warnings: [],
    hashtag_count: 2,
  };
  const currentPrompt = "Change only the address and return exactly 7 hashtags.";
  const formData = buildImageCaptionFormData({
    imageFile: originalImage,
    message: currentPrompt,
    messages: history,
    hashtagCount: 7,
    previousResult: latestStructuredResult,
  });

  assert.equal(formData.get("image").name, originalImage.name);
  assert.equal(formData.get("message"), currentPrompt);
  assert.equal(JSON.parse(formData.get("messages")).length, AI_CHAT_MAX_HISTORY_MESSAGES);
  assert.equal(formData.get("hashtag_count"), "7");
  assert.deepEqual(JSON.parse(formData.get("previous_result")), latestStructuredResult);
});

test("long history trimming keeps settings-only follow-up instructions", () => {
  const conversation = Array.from({ length: 8 }, (_, index) => ({
    requestMessage: `Request ${index}`,
    result: { caption: `Caption ${index}`, hashtags: ["#tag"] },
  }));
  const history = buildConversationHistory(conversation);
  const currentMessage = buildImageCaptionMessage({
    message: "",
    tone: "FRIENDLY",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "RELEVANT",
    isFollowUp: true,
    changedPreferences: { tone: "FRIENDLY" },
  });
  const formData = buildImageCaptionFormData({
    imageFile: imageFile(),
    message: currentMessage,
    messages: history,
    hashtagCount: 5,
    previousResult: { caption: "Latest", hashtags: ["#latest"], extracted_info: {} },
  });

  assert.match(formData.get("message"), /Tone: friendly/);
  assert.equal(JSON.parse(formData.get("messages")).length, AI_CHAT_MAX_HISTORY_MESSAGES);
  assert.equal(formData.get("hashtag_count"), "5");
  assert.ok(formData.get("previous_result"));
});

test("multipart payload contains the original file and resolved backend hashtag count", () => {
  const originalFile = imageFile({ name: "original.webp", type: "image/webp" });
  const messages = [{ role: "user", content: "First" }, { role: "assistant", content: "Answer" }];
  const formData = buildImageCaptionFormData({
    imageFile: originalFile,
    message: "Follow up",
    messages,
    hashtagCount: resolveEffectiveHashtagCount({
      message: "change the hashtag count to 5",
      selectedCount: 10,
      previouslyAppliedPreferences: { hashtagCount: 10 },
      previouslyAppliedCount: 10,
      maxCount: 30,
    }).count,
  });

  assert.equal(formData.get("image").name, "original.webp");
  assert.equal(formData.get("image").type, "image/webp");
  assert.equal(formData.get("message"), "Follow up");
  assert.deepEqual(JSON.parse(formData.get("messages")), messages);
  assert.equal(formData.get("hashtag_count"), "5");
  assert.equal([...formData.keys()].sort().join(","), "hashtag_count,image,message,messages");
});

test("carousel multipart payload uses repeated images fields in the selected order", () => {
  const selectedFiles = [
    imageFile({ name: "slide-1.jpg", type: "image/jpeg" }),
    imageFile({ name: "slide-2.webp", type: "image/webp" }),
    imageFile({ name: "slide-3.png", type: "image/png" }),
  ];
  const messages = [{ role: "user", content: "First turn" }, { role: "assistant", content: "Previous response" }];
  const previousResult = { caption: "Existing", hashtags: ["#existing"], extracted_info: {} };
  const formData = buildImageCaptionFormData({
    imageFiles: selectedFiles,
    message: "Write one caption for these slides.",
    messages,
    hashtagCount: 5,
    previousResult,
  });

  assert.deepEqual(formData.getAll("images").map((file) => file.name), [
    "slide-1.jpg", "slide-2.webp", "slide-3.png",
  ]);
  assert.equal(formData.get("image"), null);
  assert.equal(formData.get("message"), "Write one caption for these slides.");
  assert.deepEqual(JSON.parse(formData.get("messages")), messages);
  assert.equal(formData.get("hashtag_count"), "5");
  assert.deepEqual(JSON.parse(formData.get("previous_result")), previousResult);
  assert.deepEqual([...formData.keys()].filter((key) => key === "image" || key === "images"), ["images", "images", "images"]);
});

test("multipart builder rejects ambiguous image arguments and carousel limits", () => {
  assert.throws(() => buildImageCaptionFormData({
    imageFile: imageFile(),
    imageFiles: [imageFile({ name: "another.jpg" })],
    message: "Caption",
    messages: [],
    hashtagCount: 5,
  }), /either one image or an image collection/);
  assert.throws(() => buildImageCaptionFormData({
    imageFiles: Array.from({ length: 11 }, (_, index) => imageFile({ name: `slide-${index}.jpg` })),
    message: "Caption",
    messages: [],
    hashtagCount: 5,
  }), /no more than 10 images/);
});

test("prompt-only multipart payload omits image and retains the chat fields", () => {
  const messages = [];
  const formData = buildImageCaptionFormData({
    imageFile: null,
    message: "Write a caption for this launch script.",
    messages,
    hashtagCount: 5,
  });

  assert.equal(formData.get("image"), null);
  assert.equal(formData.get("message"), "Write a caption for this launch script.");
  assert.deepEqual(JSON.parse(formData.get("messages")), messages);
  assert.equal(formData.get("hashtag_count"), "5");
  assert.throws(() => buildImageCaptionFormData({
    imageFile: null,
    message: "  \n ",
    messages,
    hashtagCount: 5,
  }), /Enter a prompt or upload an image/);
});

test("follow-up multipart payload includes the complete previous structured result", () => {
  const previousResult = {
    caption: "Current caption",
    hashtags: ["#one"],
    extracted_info: { address: "Madurai", dates: ["2026-12-25"] },
    warnings: [],
    hashtag_count: 1,
  };
  const formData = buildImageCaptionFormData({
    imageFile: imageFile(),
    message: "Change address.",
    messages: [{ role: "user", content: "Write a caption." }, { role: "assistant", content: "Current caption" }],
    hashtagCount: 1,
    previousResult,
  });

  assert.deepEqual(JSON.parse(formData.get("previous_result")), previousResult);
});

test("mocked chat service sends the same original image and history on each turn", async () => {
  const originalFile = imageFile({ name: "same-original.jpg" });
  const responseData = {
    caption: "Generated caption",
    hashtags: ["#example"],
    extracted_info: { brand: "Example", features: [], offers: [] },
    warnings: [],
    hashtag_count: 1,
  };
  const calls = [];
  const apiClient = {
    async post(...args) {
      calls.push(args);
      return { data: { success: true, data: responseData } };
    },
  };
  const firstPayload = {
    imageFile: originalFile,
    message: "First",
    messages: [],
    hashtagCount: 1,
    idempotencyKey: "00000000-0000-4000-8000-000000000001",
  };
  const firstResult = await postImageCaptionTurn(apiClient, firstPayload);
  const secondResult = await postImageCaptionTurn(apiClient, {
    ...firstPayload,
    message: "Follow up",
    messages: [{ role: "user", content: "First" }, { role: "assistant", content: "First answer" }],
    previousResult: responseData,
  });

  assert.equal(firstResult, responseData);
  assert.equal(secondResult, responseData);
  assert.equal(calls.length, 2);
  assert.equal(calls[0][0], "/ai/captions/chat/");
  assert.equal(calls[1][0], "/ai/captions/chat/");
  assert.equal(calls[0][1].get("image").name, "same-original.jpg");
  assert.equal(calls[1][1].get("image").name, "same-original.jpg");
  assert.equal(calls[0][1].get("message"), "First");
  assert.equal(calls[1][1].get("message"), "Follow up");
  assert.equal(calls[1][1].get("messages").includes("assistant"), true);
  assert.deepEqual(JSON.parse(calls[1][1].get("previous_result")), responseData);
  assert.equal(calls[0][2].timeout, 180_000);
  assert.equal(calls[0][2].signal, undefined);
  assert.equal(calls[0][2].headers["Idempotency-Key"], firstPayload.idempotencyKey);
  assert.equal(calls[1][2].headers["Idempotency-Key"], firstPayload.idempotencyKey);
});

test("mocked chat service resends the same ordered carousel files on follow-up", async () => {
  const originalFiles = [
    imageFile({ name: "original-slide-1.jpg" }),
    imageFile({ name: "original-slide-2.png", type: "image/png" }),
  ];
  const responseData = { caption: "One carousel caption", hashtags: ["#carousel"] };
  const calls = [];
  const apiClient = {
    async post(...args) {
      calls.push(args);
      return { data: { success: true, data: responseData } };
    },
  };
  const initial = {
    imageFiles: originalFiles,
    message: "Generate one caption.",
    messages: [],
    hashtagCount: 1,
    idempotencyKey: "00000000-0000-4000-8000-000000000002",
  };

  await postImageCaptionTurn(apiClient, initial);
  await postImageCaptionTurn(apiClient, {
    ...initial,
    message: "Change only the tone.",
    messages: [{ role: "user", content: "Generate one caption." }, { role: "assistant", content: "One carousel caption" }],
    previousResult: responseData,
  });

  for (const [url, formData] of calls.map(([requestUrl, data]) => [requestUrl, data])) {
    assert.equal(url, "/ai/captions/chat/");
    assert.deepEqual(formData.getAll("images").map((file) => file.name), [
      "original-slide-1.jpg", "original-slide-2.png",
    ]);
    assert.equal(formData.get("image"), null);
  }
  assert.equal(calls[1][1].get("messages").includes("assistant"), true);
  assert.deepEqual(JSON.parse(calls[1][1].get("previous_result")), responseData);
  assert.equal(calls[0][2].headers["Idempotency-Key"], initial.idempotencyKey);
  assert.equal(calls[1][2].headers["Idempotency-Key"], initial.idempotencyKey);
});

test("Use Caption text combines caption and hashtags for the existing editor", () => {
  assert.equal(
    formatCaptionForCreatePost({ caption: "  Weekend offer  ", hashtags: ["#weekend", "#sale"] }),
    "Weekend offer\n\n#weekend #sale",
  );
});
