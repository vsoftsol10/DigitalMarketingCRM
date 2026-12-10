export const AI_IMAGE_MAX_BYTES = 30 * 1024 * 1024;
export const AI_IMAGE_MAX_COUNT = 10;
export const AI_IMAGE_MAX_TOTAL_BYTES = 300 * 1024 * 1024;
export const AI_IMAGE_MAX_PIXELS = 20_000_000;
export const AI_IMAGE_MAX_DIMENSION = 8_000;
export const AI_CHAT_MAX_HISTORY_MESSAGES = 12;
export const AI_CHAT_MAX_MESSAGE_LENGTH = 2_000;

const ALLOWED_IMAGE_TYPES = new Set([
  "image/jpeg",
  "image/jpg",
  "image/png",
  "image/webp",
]);

const HTML_ENTITY_VALUES = {
  amp: "&",
  apos: "'",
  bull: "•",
  copy: "©",
  euro: "€",
  gt: ">",
  hellip: "…",
  lt: "<",
  mdash: "—",
  nbsp: " ",
  ndash: "–",
  pound: "£",
  quot: '"',
  reg: "®",
};
const ENTITY_PATTERN = /&(#(?:x[\da-f]{1,8}|\d{1,10})|[a-z][a-z\d]+);/gi;
const PLACEHOLDER_PATTERN = /^(?:n\/?a|none|null|unknown|unavailable|not\s+(?:provided|available|found|specified|mentioned|identified|visible|detected|listed|stated)|no\s+(?:information|details|data|value)(?:\s+(?:provided|available|found|identified|specified|mentioned|listed|stated))?)[\s.!?]*$/i;
const ABSENCE_VALUE_PATTERN = /^(?:.*\s)?(?:not\s+(?:provided|available|found|specified|mentioned|identified|visible|detected|listed|stated)|unavailable)(?:\s+(?:in|from|on|within)\s+(?:the\s+)?(?:source|image|prompt|text)\b.*)?[\s.!?]*$/i;
const ABSENCE_WARNING_PATTERN = /\b(?:not\s+(?:provided|available|found|specified|mentioned|identified|visible|detected|listed|stated)|unavailable|could not\s+(?:find|identify|read)|cannot\s+(?:find|identify|read)|no\s+(?:(?:[\w-]+\s+){0,3})(?:information|details|data|value|brand(?:\s+name)?|price|contact(?:\s+(?:number|details|information))?|address|dates?|features?|offers?)(?:\s+(?:was|were|is|are))?\s+(?:provided|available|found|identified|specified|mentioned|visible|detected|listed|stated))\b/i;
const MATERIAL_WARNING_PATTERN = /\b(?:conflict(?:ing)?|contradict(?:ory|ion)?|inconsistent|illegible|unreadable|blurr?y|unclear|uncertain|ambiguous|verify|verification|mismatch|safety|unsafe|risk)\b/i;
export function decodeCaptionText(value) {
  if (typeof value !== "string") return "";

  return value.replace(ENTITY_PATTERN, (entity, reference) => {
    if (reference[0] !== "#") {
      return HTML_ENTITY_VALUES[reference.toLowerCase()] ?? entity;
    }

    const isHex = reference[1]?.toLowerCase() === "x";
    const codePoint = Number.parseInt(reference.slice(isHex ? 2 : 1), isHex ? 16 : 10);
    if (!Number.isInteger(codePoint) || codePoint < 1 || codePoint > 0x10FFFF
      || (codePoint >= 0xD800 && codePoint <= 0xDFFF)) {
      return entity;
    }

    try {
      return String.fromCodePoint(codePoint);
    } catch {
      return entity;
    }
  });
}

function normalizeDisplayText(value) {
  return decodeCaptionText(value).replace(/[\s\u00A0]+/gu, " ").trim();
}

function isMeaningfulExtractedValue(value) {
  return Boolean(value)
    && !PLACEHOLDER_PATTERN.test(value)
    && !ABSENCE_VALUE_PATTERN.test(value);
}

export function describeExtractedInfo(info) {
  if (!info || typeof info !== "object" || Array.isArray(info)) return [];

  return Object.entries(info).flatMap(([key, rawValue]) => {
    if (key === "category" || key === "sections") return [];
    const values = Array.isArray(rawValue) ? rawValue : [rawValue];
    const displayValues = values
      .filter((value) => typeof value === "string")
      .map(normalizeDisplayText)
      .filter(isMeaningfulExtractedValue);
    if (!displayValues.length) return [];

    const label = key.replaceAll("_", " ").replace(/^\w/, (letter) => letter.toUpperCase());
    return [{ label, value: displayValues.join(", "), source: "poster" }];
  });
}

function displayCategory(category) {
  const normalized = normalizeDisplayText(category);
  if (!normalized || normalized.toLowerCase() === "other") return "";
  return normalized
    .replaceAll("_", " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function dynamicInformationGroups(sections, source) {
  if (!Array.isArray(sections)) return [];

  const seen = new Set();
  return sections.flatMap((section) => {
    const heading = normalizeDisplayText(section?.heading);
    if (!heading || !Array.isArray(section?.items)) return [];
    const items = section.items.flatMap((item) => {
      if (item?.source !== source) return [];
      const label = normalizeDisplayText(item.label);
      const value = normalizeDisplayText(item.value);
      if (!label || !value || !isMeaningfulExtractedValue(label)
        || !isMeaningfulExtractedValue(value)) return [];
      const identity = `${label.toLocaleLowerCase()}\u0000${value.toLocaleLowerCase()}`;
      if (seen.has(identity)) return [];
      seen.add(identity);
      return [{ label, value }];
    });
    return items.length ? [{ heading, items }] : [];
  });
}

export function getVisibleCaptionWarnings(warnings) {
  if (!Array.isArray(warnings)) return [];

  return warnings.flatMap((warning) => {
    const text = normalizeDisplayText(warning);
    if (!text || (ABSENCE_WARNING_PATTERN.test(text) && !MATERIAL_WARNING_PATTERN.test(text))) {
      return [];
    }
    return [text];
  });
}

export function buildCaptionResultSections(result) {
  const sections = [{
    type: "caption",
    label: "Generated Caption",
    value: result?.caption ?? "",
  }];
  const info = result?.extracted_info;
  const posterGroups = dynamicInformationGroups(info?.sections, "poster");
  const promptGroups = dynamicInformationGroups(info?.sections, "prompt");
  const category = displayCategory(info?.category);
  if (posterGroups.length) {
    sections.push({
      type: "extracted_info",
      label: "Extracted Poster Information",
      category,
      groups: posterGroups,
    });
  }
  if (promptGroups.length) {
    sections.push({
      type: "prompt_info",
      label: "Information from Prompt",
      category,
      groups: promptGroups,
    });
  }
  if (!posterGroups.length && !promptGroups.length) {
    const legacyItems = describeExtractedInfo(info);
    if (legacyItems.length) {
      sections.push({
        type: "extracted_info",
        label: "Extracted Poster Information",
        groups: [{ heading: "", items: legacyItems }],
      });
    }
  }

  const warnings = getVisibleCaptionWarnings(result?.warnings);
  if (warnings.length) sections.push({ type: "warnings", warnings });

  if (Array.isArray(result?.hashtags) && result.hashtags.length) {
    sections.push({
      type: "hashtags",
      label: "Hashtags",
      value: result.hashtags.join(" "),
    });
  }
  return sections;
}

export function validateImageFile(file, { width, height } = {}) {
  if (!file || !ALLOWED_IMAGE_TYPES.has(String(file.type || "").toLowerCase())) {
    return { valid: false, error: "Choose a JPEG, PNG, or WEBP image." };
  }

  if (!Number.isFinite(file.size) || file.size <= 0) {
    return { valid: false, error: "Choose a non-empty image file." };
  }

  if (file.size > AI_IMAGE_MAX_BYTES) {
    return { valid: false, error: "The image must be 30 MiB or smaller." };
  }

  if (width == null && height == null) {
    return { valid: true, requiresDimensions: true, error: "" };
  }

  if (!Number.isFinite(width) || !Number.isFinite(height) || width < 1 || height < 1) {
    return { valid: false, error: "The image dimensions could not be read." };
  }

  if (width > AI_IMAGE_MAX_DIMENSION || height > AI_IMAGE_MAX_DIMENSION) {
    return { valid: false, error: "The image must be no wider or taller than 8,000 pixels." };
  }

  if (width * height > AI_IMAGE_MAX_PIXELS) {
    return { valid: false, error: "The image must be 20 megapixels or smaller." };
  }

  return { valid: true, requiresDimensions: false, error: "" };
}

function imageFileIdentity(file) {
  return [file?.name || "", file?.size ?? "", file?.lastModified ?? "", file?.type || ""]
    .join("\u0000");
}

export function validateImageSelection(files, existingImages = []) {
  const selectedFiles = Array.from(files || []);
  if (!selectedFiles.length) {
    return { valid: false, error: "Choose at least one image." };
  }
  if (existingImages.length + selectedFiles.length > AI_IMAGE_MAX_COUNT) {
    return { valid: false, error: `Select no more than ${AI_IMAGE_MAX_COUNT} images.` };
  }

  const knownFiles = new Set(existingImages.map((image) => imageFileIdentity(image.file)));
  let totalBytes = existingImages.reduce((total, image) => total + image.file.size, 0);
  for (const file of selectedFiles) {
    const validation = validateImageFile(file);
    if (!validation.valid) {
      const fileName = file?.name ? `“${file.name}”: ` : "";
      return { valid: false, error: `${fileName}${validation.error}` };
    }

    const identity = imageFileIdentity(file);
    if (knownFiles.has(identity)) {
      return {
        valid: false,
        error: `“${file.name || "This image"}” is already selected. Remove it before adding it again.`,
      };
    }
    knownFiles.add(identity);
    totalBytes += file.size;
    if (totalBytes > AI_IMAGE_MAX_TOTAL_BYTES) {
      const limitMiB = AI_IMAGE_MAX_TOTAL_BYTES / (1024 * 1024);
      return { valid: false, error: `The selected images must total ${limitMiB} MiB or less.` };
    }
  }

  return { valid: true, error: "" };
}

export function createCaptionImageRecord({ id, file, previewUrl }) {
  return {
    id,
    file,
    previewUrl,
    width: null,
    height: null,
    ready: false,
    error: "",
  };
}

const CAPTION_PREFERENCE_FIELDS = [
  "tone",
  "length",
  "hashtagPreference",
  "hashtagCount",
  "includeEmoji",
];

export function captureCaptionPreferences(state) {
  return Object.fromEntries(
    CAPTION_PREFERENCE_FIELDS.map((field) => [field, state[field]]),
  );
}

export function getChangedCaptionPreferences(current, previouslyApplied) {
  if (!previouslyApplied) return {};
  return Object.fromEntries(
    CAPTION_PREFERENCE_FIELDS
      .filter((field) => current[field] !== previouslyApplied[field])
      .map((field) => [field, current[field]]),
  );
}

const HASHTAG_COUNT_WORDS = {
  zero: 0,
  one: 1,
  two: 2,
  three: 3,
  four: 4,
  five: 5,
  six: 6,
  seven: 7,
  eight: 8,
  nine: 9,
  ten: 10,
  eleven: 11,
  twelve: 12,
  thirteen: 13,
  fourteen: 14,
  fifteen: 15,
  sixteen: 16,
  seventeen: 17,
  eighteen: 18,
  nineteen: 19,
  twenty: 20,
  thirty: 30,
  forty: 40,
  fifty: 50,
  sixty: 60,
  seventy: 70,
  eighty: 80,
  ninety: 90,
};
const HASHTAG_COUNT_UNITS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
const HASHTAG_COUNT_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"];
const HASHTAG_COUNT_TOKEN = `(?:\\d+|(?:${HASHTAG_COUNT_TENS.join("|")})[- ](?:${HASHTAG_COUNT_UNITS.join("|")})|${Object.keys(HASHTAG_COUNT_WORDS).join("|")})`;
const HASHTAG_COUNT_CHANGE_VERB = "(?:change|update|set|make)";

function parseHashtagCountToken(token) {
  if (/^\d+$/.test(token)) return Number(token);
  const normalized = token.toLowerCase().replace("-", " ");
  if (normalized.includes(" ")) {
    const [tens, unit] = normalized.split(" ");
    return HASHTAG_COUNT_WORDS[tens] + HASHTAG_COUNT_WORDS[unit];
  }
  return HASHTAG_COUNT_WORDS[normalized];
}

function parseExplicitHashtagCount(message, maxCount) {
  const text = String(message || "");
  const ignoredRanges = [...text.matchAll(
    new RegExp(`\\b(?:don't|do not|never|avoid)\\s+(?:(?:generate|create|give(?:\\s+me)?|add|use|include|make|provide|write|return|want|need)\\s+(?:exactly\\s+)?${HASHTAG_COUNT_TOKEN}\\s+hashtags?|${HASHTAG_COUNT_CHANGE_VERB}\\s+(?:(?:the\\s+)?hashtag\\s+count|(?:the\\s+)?hashtags?)\\s+(?:(?:to|at|as)\\s+)?${HASHTAG_COUNT_TOKEN})\\b`, "gi"),
  )].map((match) => [match.index, match.index + match[0].length]);
  const candidates = [];
  const addMatches = (pattern) => {
    for (const match of text.matchAll(pattern)) {
      const start = match.index;
      if (ignoredRanges.some(([from, to]) => start >= from && start < to)) continue;
      candidates.push(parseHashtagCountToken(match[1]));
    }
  };

  const alternativeCountPattern = new RegExp(
    `\\b${HASHTAG_COUNT_CHANGE_VERB}\\s+(?:the\\s+)?(?:hashtag\\s+count|hashtags?)\\s+(?:(?:to|at|as)\\s+)?(${HASHTAG_COUNT_TOKEN})\\s+(?:or|and)\\s+(${HASHTAG_COUNT_TOKEN})\\b`,
    "gi",
  );
  for (const match of text.matchAll(alternativeCountPattern)) {
    if (ignoredRanges.some(([from, to]) => match.index >= from && match.index < to)) continue;
    candidates.push(parseHashtagCountToken(match[1]), parseHashtagCountToken(match[2]));
  }

  addMatches(new RegExp(`\\b(?:generate|create|give(?:\\s+me)?|add|use|include|make|provide|write|return|want|need)\\s+(?:exactly\\s+)?(${HASHTAG_COUNT_TOKEN})\\s+hashtags?\\b`, "gi"));
  addMatches(new RegExp(`\\b${HASHTAG_COUNT_CHANGE_VERB}\\s+(?:the\\s+)?hashtag\\s+count\\s+(?:(?:to|at|as)\\s+)?(${HASHTAG_COUNT_TOKEN})\\b`, "gi"));
  addMatches(new RegExp(`\\b${HASHTAG_COUNT_CHANGE_VERB}\\s+(?:the\\s+)?hashtags?\\s+(?:to|at|as)\\s+(${HASHTAG_COUNT_TOKEN})\\b`, "gi"));
  addMatches(new RegExp(`\\bexactly\\s+(${HASHTAG_COUNT_TOKEN})\\s+hashtags?\\b`, "gi"));
  addMatches(new RegExp(`^\\s*(?:please\\s+)?(${HASHTAG_COUNT_TOKEN})\\s+hashtags?\\s*[.!]?\\s*$`, "gim"));

  const uniqueCounts = [...new Set(candidates)];
  if (uniqueCounts.length > 1) {
    return { error: "Please specify one clear hashtag count." };
  }

  if (uniqueCounts.length === 1) {
    const count = uniqueCounts[0];
    if (count < 1 || count > maxCount) {
      return { error: `Hashtag count must be between 1 and ${maxCount}.` };
    }
    return { count, explicit: true };
  }

  const incompleteCountChange = new RegExp(
    `\\b${HASHTAG_COUNT_CHANGE_VERB}\\s+(?:the\\s+)?hashtag\\s+count\\b`,
    "i",
  ).exec(text);
  if (incompleteCountChange && !ignoredRanges.some(([from, to]) => (
    incompleteCountChange.index >= from && incompleteCountChange.index < to
  ))) {
    return { error: "Please specify one clear hashtag count." };
  }

  const countMentions = [...text.matchAll(new RegExp(`\\b${HASHTAG_COUNT_TOKEN}\\s+hashtags?\\b`, "gi"))];
  const unsupportedMentions = countMentions.filter((match) =>
    !ignoredRanges.some(([from, to]) => match.index >= from && match.index < to),
  );
  if (unsupportedMentions.length) {
    return { error: "Please request one clear hashtag count, such as ‘Generate exactly 7 hashtags.’" };
  }

  return { count: null, explicit: false };
}

export function resolveEffectiveHashtagCount({
  message,
  selectedCount,
  previouslyAppliedPreferences,
  previouslyAppliedCount,
  maxCount,
}) {
  const promptCount = parseExplicitHashtagCount(message, maxCount);
  if (promptCount.error) return promptCount;
  if (promptCount.explicit) return promptCount;

  const countChanged = previouslyAppliedPreferences
    && selectedCount !== previouslyAppliedPreferences.hashtagCount;
  return {
    count: countChanged || previouslyAppliedCount == null
      ? selectedCount
      : previouslyAppliedCount,
    explicit: false,
  };
}

export function claimCaptionRequest(lockRef, token) {
  if (lockRef.current !== null) return false;
  lockRef.current = token;
  return true;
}

export function releaseCaptionRequest(lockRef, token) {
  if (lockRef.current !== token) return false;
  lockRef.current = null;
  return true;
}

export function createCaptionIdempotencyKey(cryptoSource = globalThis.crypto) {
  if (typeof cryptoSource?.randomUUID === "function") {
    return cryptoSource.randomUUID();
  }
  if (typeof cryptoSource?.getRandomValues !== "function") {
    throw new Error("Secure request identifiers are unavailable in this browser.");
  }

  const bytes = cryptoSource.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

export function createImageCaptionInitialState() {
  return {
    open: false,
    images: [],
    imageError: "",
    prompt: "",
    tone: "PROFESSIONAL",
    length: "MEDIUM",
    includeEmoji: true,
    hashtagPreference: "RELEVANT",
    hashtagCount: 5,
    appliedPreferences: null,
    appliedHashtagCount: null,
    conversation: [],
    currentResult: null,
    loading: false,
    error: "",
    retryMessage: null,
    retryRequest: null,
  };
}

export function imageCaptionAssistantReducer(state, action) {
  switch (action.type) {
    case "open":
      return { ...createImageCaptionInitialState(), open: true };
    case "close":
      return createImageCaptionInitialState();
    case "set-field":
      return { ...state, [action.field]: action.value };
    case "images-selected":
      return {
        ...state,
        images: action.replace ? action.images : [...state.images, ...action.images],
        imageError: "",
        prompt: "",
        conversation: [],
        currentResult: null,
        appliedPreferences: null,
        appliedHashtagCount: null,
        error: "",
        retryMessage: null,
        retryRequest: null,
      };
    case "image-validated":
      return {
        ...state,
        images: state.images.map((image) => image.id === action.id
          ? {
            ...image,
            width: action.width,
            height: action.height,
            ready: action.valid,
            error: action.error || "",
          }
          : image),
      };
    case "file-selection-error":
      return { ...state, imageError: action.error };
    case "image-removed":
      return {
        ...state,
        images: state.images.filter((image) => image.id !== action.id),
        imageError: "",
        prompt: "",
        conversation: [],
        currentResult: null,
        appliedPreferences: null,
        appliedHashtagCount: null,
        error: "",
        retryMessage: null,
        retryRequest: null,
      };
    case "image-reordered": {
      const images = [...state.images];
      const [image] = images.splice(action.from, 1);
      images.splice(action.to, 0, image);
      return {
        ...state,
        images,
        prompt: "",
        conversation: [],
        currentResult: null,
        appliedPreferences: null,
        appliedHashtagCount: null,
        error: "",
        retryMessage: null,
        retryRequest: null,
      };
    }
    case "request-started":
      return { ...state, loading: true, error: "", retryMessage: null, retryRequest: null };
    case "request-succeeded": {
      const isClarification = action.turn.result?.clarification_required === true;
      return {
        ...state,
        loading: false,
        prompt: "",
        error: "",
        retryMessage: null,
        retryRequest: null,
        conversation: [...state.conversation, action.turn],
        currentResult: isClarification ? state.currentResult : action.turn.result,
        appliedPreferences: isClarification
          ? state.appliedPreferences
          : (action.appliedPreferences || state.appliedPreferences),
        appliedHashtagCount: isClarification
          ? state.appliedHashtagCount
          : (action.effectiveHashtagCount ?? state.appliedHashtagCount),
      };
    }
    case "request-failed":
      return {
        ...state,
        loading: false,
        error: action.error,
        retryMessage: action.message,
        retryRequest: action.retryRequest || null,
      };
    case "clear-conversation":
      return {
        ...state,
        conversation: [],
        currentResult: null,
        appliedPreferences: null,
        appliedHashtagCount: null,
        prompt: "",
        error: "",
        retryMessage: null,
        retryRequest: null,
      };
    default:
      return state;
  }
}

export function canSubmitCaptionRequest({
  imageFile,
  imageReady,
  message,
  loading,
  hasPreviousResult = false,
  hasPreferenceChanges = false,
  requestLimitReached = false,
  requestInFlight = false,
}) {
  if (loading || requestInFlight || requestLimitReached) return false;
  if (hasPreviousResult) {
    return Boolean(String(message || "").trim()) || hasPreferenceChanges;
  }
  if (imageFile) return imageReady;
  return Boolean(String(message || "").trim());
}

export function buildImageCaptionMessage({
  message,
  tone,
  length,
  includeEmoji,
  hashtagPreference,
  hasImage = true,
  isFollowUp = false,
  changedPreferences = null,
}) {
  const userRequest = String(message || "").trim();
  if (isFollowUp) {
    const changed = changedPreferences || {};
    const preferenceLines = [];
    if (Object.hasOwn(changed, "tone")) preferenceLines.push(`Tone: ${changed.tone.toLowerCase()}.`);
    if (Object.hasOwn(changed, "length")) preferenceLines.push(`Caption length: ${changed.length.toLowerCase()}.`);
    if (Object.hasOwn(changed, "includeEmoji")) {
      preferenceLines.push(`Emoji preference: ${changed.includeEmoji ? "include" : "avoid"}.`);
    }
    if (Object.hasOwn(changed, "hashtagPreference")) {
      preferenceLines.push(`Hashtag preference: ${changed.hashtagPreference.toLowerCase().replaceAll("_", " ")}.`);
    }
    if (Object.hasOwn(changed, "hashtagCount")) {
      preferenceLines.push(`Hashtag count: exactly ${changed.hashtagCount}.`);
    }
    if (!userRequest && !preferenceLines.length) return "";

    const request = userRequest
      ? `Latest user follow-up (highest priority): ${userRequest}`
      : "Apply only the following changed preferences to the existing result.";
    return preferenceLines.length
      ? `${request}\n\nChanged UI preferences (lower priority; apply only when they do not conflict with the user request): ${preferenceLines.join(" ")}`
      : request;
  }

  if (!hasImage && !userRequest) return "";
  const request = userRequest
    || "Analyze this image and create a professional social media caption.";
  const preferences = [
    `Tone: ${tone.toLowerCase()}.`,
    `Caption length: ${length.toLowerCase()}.`,
    `Emoji: ${includeEmoji ? "include" : "avoid"}.`,
    `Hashtag preference: ${hashtagPreference.toLowerCase().replaceAll("_", " ")}.`,
  ].join(" ");

  return `${request}\n\nPreferences: ${preferences}`;
}

export function buildConversationHistory(
  conversation,
  maxMessages = AI_CHAT_MAX_HISTORY_MESSAGES,
) {
  const maxTurns = Math.max(0, Math.floor(maxMessages / 2));
  const recentTurns = maxTurns ? conversation.slice(-maxTurns) : [];
  return recentTurns.flatMap((turn) => [
    { role: "user", content: turn.requestMessage },
    {
      role: "assistant",
      content: turn.result?.clarification_required
        ? `Clarification needed: ${turn.result.clarification_question || "Please clarify the requested edit."}`
        : [
          `Caption: ${turn.result.caption || ""}`,
          `Hashtags: ${(turn.result.hashtags || []).join(" ")}`,
        ].join("\n").slice(0, AI_CHAT_MAX_MESSAGE_LENGTH),
    },
  ]);
}

export function buildImageCaptionFormData({
  imageFile,
  imageFiles,
  message,
  messages,
  hashtagCount,
  previousResult,
}, formData = new FormData()) {
  if (imageFile && Array.isArray(imageFiles) && imageFiles.length) {
    throw new TypeError("Send either one image or an image collection, not both.");
  }
  const selectedFiles = Array.isArray(imageFiles)
    ? imageFiles
    : (imageFile ? [imageFile] : []);
  if (!selectedFiles.length && !String(message || "").trim()) {
    throw new TypeError("Enter a prompt or upload an image.");
  }

  if (selectedFiles.length > 1) {
    const validation = validateImageSelection(selectedFiles);
    if (!validation.valid) throw new TypeError(validation.error);
    selectedFiles.forEach((file) => formData.append("images", file, file.name));
  } else if (selectedFiles.length === 1) {
    formData.append("image", selectedFiles[0], selectedFiles[0].name);
  }
  formData.append("message", message);
  formData.append("messages", JSON.stringify(messages));
  formData.append("hashtag_count", String(hashtagCount));
  if (previousResult) {
    formData.append("previous_result", JSON.stringify(previousResult));
  }
  return formData;
}

export function formatCaptionForCreatePost(result) {
  return [result?.caption?.trim(), result?.hashtags?.join(" ")]
    .filter(Boolean)
    .join("\n\n");
}

export function revokePreviewUrl(url, revoke = URL.revokeObjectURL) {
  if (url && typeof revoke === "function") revoke(url);
}

export function revokeImagePreviewUrls(images, revoke = URL.revokeObjectURL) {
  for (const image of images || []) revokePreviewUrl(image.previewUrl, revoke);
}
