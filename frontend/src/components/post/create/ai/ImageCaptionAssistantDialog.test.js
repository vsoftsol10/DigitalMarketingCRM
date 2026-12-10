import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  buildCaptionResultSections,
  buildImageCaptionFormData,
  formatCaptionForCreatePost,
} from "../../../../utils/ai/imageCaptionAssistant.js";

const dialogPath = join(dirname(fileURLToPath(import.meta.url)), "ImageCaptionAssistantDialog.jsx");
const dialogSource = readFileSync(dialogPath, "utf8");
const createPostSource = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "../../../../pages/posts/CreatePost.jsx"),
  "utf8",
);
const captionSectionSource = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "../caption/CaptionSection.jsx"),
  "utf8",
);
const aiCaptionSectionSource = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "./AICaptionSection.jsx"),
  "utf8",
);
const aiGenerateButtonSource = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "./AIGenerateButton.jsx"),
  "utf8",
);
const visibleSectionTypes = new Set(["caption", "hashtags"]);

const resultFor = (source) => ({
  caption: "VISIBLE_CAPTION",
  hashtags: ["#VisibleTag", "#SecondTag"],
  warnings: ["HIDDEN_WARNING"],
  extracted_info: {
    category: "hidden_category",
    sections: [{
      heading: "HIDDEN_HEADING",
      items: [{
        label: "HIDDEN_LABEL",
        value: "HIDDEN_VALUE",
        source,
      }],
    }],
  },
});

const modeFixtures = [
  ["image only", resultFor("poster")],
  ["image plus prompt", {
    ...resultFor("poster"),
    extracted_info: {
      ...resultFor("poster").extracted_info,
      sections: [{
        heading: "HIDDEN_HEADING",
        items: [
          { label: "HIDDEN_POSTER_LABEL", value: "HIDDEN_POSTER_VALUE", source: "poster" },
          { label: "HIDDEN_PROMPT_LABEL", value: "HIDDEN_PROMPT_VALUE", source: "prompt" },
        ],
      }],
    },
  }],
  ["prompt only", resultFor("prompt")],
  ["Reel Script only", resultFor("prompt")],
];

test("dialog result rendering allows only caption and hashtags for every input mode", async (t) => {
  assert.match(
    dialogSource,
    /if \(section\.type !== "caption" && section\.type !== "hashtags"\) return null;/,
    "the dialog should return before rendering every unapproved section type",
  );

  for (const [mode, result] of modeFixtures) {
    await t.test(mode, () => {
      const sections = buildCaptionResultSections(result);
      const displayedSections = sections.filter((section) => visibleSectionTypes.has(section.type));

      assert.deepEqual(displayedSections.map((section) => section.type), ["caption", "hashtags"]);
      assert.equal(displayedSections[0].value, "VISIBLE_CAPTION");
      assert.equal(displayedSections[1].value, "#VisibleTag #SecondTag");
      assert.equal(sections.some((section) => section.type === "prompt_info"),
        result.extracted_info.sections.some((group) => group.items.some((item) => item.source === "prompt")));
      assert.equal(sections.some((section) => section.type === "extracted_info"),
        result.extracted_info.sections.some((group) => group.items.some((item) => item.source === "poster")));
      assert.equal(result.extracted_info.category, "hidden_category");
      assert.equal(result.extracted_info.sections[0].items[0].value.startsWith("HIDDEN"), true);
    });
  }

  assert.match(dialogSource, />\s*Use Caption\s*</);
});

test("Use Caption keeps the original result and passes caption plus hashtags through the existing callback path", () => {
  const result = resultFor("prompt");
  const original = structuredClone(result);
  const callback = (caption) => caption;

  assert.match(dialogSource, /onClick=\{\(\) => applyCaptionToPost\(turn\.result\)\}/);
  assert.match(dialogSource, /onUseCaption\?\.\(caption\)/);
  assert.equal(
    callback(formatCaptionForCreatePost(result)),
    "VISIBLE_CAPTION\n\n#VisibleTag #SecondTag",
  );
  assert.deepEqual(result, original);
  assert.equal(result.extracted_info.category, "hidden_category");
});

test("follow-up multipart payload retains the original structured previousResult", () => {
  const previousResult = resultFor("prompt");
  const original = structuredClone(previousResult);
  const formData = buildImageCaptionFormData({
    imageFile: null,
    message: "Change only the tone.",
    messages: [{ role: "user", content: "Create a caption." }, { role: "assistant", content: "Caption" }],
    hashtagCount: 2,
    previousResult,
  });

  assert.deepEqual(JSON.parse(formData.get("previous_result")), original);
  assert.deepEqual(previousResult, original);
});

test("carousel dialog supports ordered multi-file selection, previews, removal, and boundary-aware reordering", () => {
  assert.match(dialogSource, /type="file"\s+multiple/);
  assert.match(dialogSource, /state\.images\.map\(\(image, index\)/);
  assert.match(dialogSource, /Slide \{index \+ 1\}/);
  assert.match(dialogSource, /draggable=\{!state\.loading\}/);
  assert.match(dialogSource, /onDragStart=\{\(event\) => handleImageDragStart\(index, event\)\}/);
  assert.match(dialogSource, /onDragOver=\{\(event\) => handleImageDragOver\(image\.id, event\)\}/);
  assert.match(dialogSource, /onDrop=\{\(event\) => handleImageDrop\(index, event\)\}/);
  assert.match(dialogSource, /event\.key === "ArrowLeft"[\s\S]*?event\.key === "ArrowRight"/);
  assert.match(dialogSource, /dispatch\(\{ type: "image-reordered", from, to \}\)/);
  assert.match(dialogSource, /aria-label=\{`Reorder slide \$\{index \+ 1\}/);
  assert.match(dialogSource, /aria-label=\{`Remove image \$\{index \+ 1\}`\}/);
  assert.match(dialogSource, /<Tooltip title="Remove image">/);
  assert.match(dialogSource, /onClick=\{\(\) => openImagePicker\(\)\}/);
  assert.match(dialogSource, /Replace all/);
});

test("image assistant entry is placed in the Caption card header without removing the text-only section", () => {
  const activeCaptionSectionSource = captionSectionSource.slice(
    captionSectionSource.lastIndexOf("export default function CaptionSection"),
  );
  assert.match(createPostSource, /<AICaptionSection \/>/);
  assert.match(
    createPostSource,
    /<CaptionSection\s+assistantEntry=\{\([\s\S]*?<ImageCaptionAssistantDialog onUseCaption=\{handleUseImageCaption\} \/>[\s\S]*?\)\}\s*\/>/,
  );
  assert.doesNotMatch(createPostSource, /<AICaptionSection \/>\s*<ImageCaptionAssistantDialog/);
  assert.match(activeCaptionSectionSource, /headerAction=\{assistantEntry\}/);
  assert.doesNotMatch(activeCaptionSectionSource, /<CaptionStats \/>[\s\S]*?\{assistantEntry\}/);
  assert.match(dialogSource, /aria-label="Open image caption assistant"/);
  assert.match(dialogSource, /onClick=\{openDialog\}/);
  assert.match(dialogSource, />\s*AI Caption\s*</);
});

test("assistant dialog and carousel thumbnails use compact responsive layouts", () => {
  assert.match(dialogSource, /maxWidth="lg"/);
  assert.match(dialogSource, /height: \{ xs: "calc\(100dvh - 16px\)", sm: "88vh" \}/);
  assert.match(
    dialogSource,
    /gridTemplateColumns: \{ xs: "repeat\(2, minmax\(0, 1fr\)\)", sm: "repeat\(3, minmax\(0, 1fr\)\)", md: "repeat\(4, minmax\(0, 1fr\)\)", lg: "repeat\(5, minmax\(0, 1fr\)\)" \}/,
  );
  assert.match(dialogSource, /objectFit: "cover"/);
  assert.match(dialogSource, /Combined size \{formatBytes\(/);
  assert.match(dialogSource, /title=\{image\.file\.name\}/);
  assert.match(dialogSource, /formatBytes\(image\.file\.size\).*image\.width.*image\.height/);
  assert.match(dialogSource, /state\.loading && \([\s\S]*?role="status"/);
});

test("text-only Generate Caption keeps its existing action and loading behavior with responsive footer styling", () => {
  const activeSectionSource = aiCaptionSectionSource.slice(
    aiCaptionSectionSource.indexOf("export default function AICaptionSection"),
  );
  assert.match(activeSectionSource, /<AIPromptField \/>[\s\S]*?<AIGenerateButton[\s\S]*?<AIToneSelect/);
  assert.match(activeSectionSource, /direction=\{\{ xs: "column", sm: "row" \}\}/);
  assert.match(activeSectionSource, /justifyContent="space-between"/);
  assert.match(activeSectionSource, /Give AI enough context to create a relevant caption\./);
  assert.match(aiGenerateButtonSource, /function handleGenerate\(\)/);
  assert.match(aiGenerateButtonSource, /onClick=\{handleGenerate\}/);
  assert.match(aiGenerateButtonSource, /loading=\{isPending\}/);
  assert.match(aiGenerateButtonSource, /fullWidth=\{false\}/);
  assert.match(aiGenerateButtonSource, /width: \{ xs: "100%", sm: "auto" \}/);
  assert.match(aiGenerateButtonSource, /justifyContent: "flex-end"/);
  assert.match(aiGenerateButtonSource, /width: "auto"/);
  assert.match(aiGenerateButtonSource, /minHeight: 38/);
});

test("carousel upload flow validates every selection and owns preview URL cleanup", () => {
  assert.match(dialogSource, /validateImageSelection\(files, replace \? \[\] : state\.images\)/);
  assert.match(dialogSource, /previewUrlsRef\.current\.add\(previewUrl\)/);
  assert.match(dialogSource, /function revokeManagedPreviewUrl\(previewUrl\)/);
  assert.match(dialogSource, /revokeImagePreviewUrls\(state\.images, revokeManagedPreviewUrl\)/);
  assert.match(dialogSource, /revokeAllPreviewUrls\(\)/);
  assert.match(dialogSource, /revokeImagePreviewUrls\(/);
  assert.match(dialogSource, /imageFiles: state\.images\.map\(\(image\) => image\.file\)/);
  assert.match(dialogSource, /imageFiles: attempt\.imageFiles/);
});

test("each new dialog submission creates a fresh key while Retry reuses its snapshot", () => {
  assert.match(dialogSource, /idempotencyKey = createCaptionIdempotencyKey\(\)/);
  assert.match(dialogSource, /attempt = \{\s*idempotencyKey,[\s\S]*?imageFiles:/);
  assert.match(dialogSource, /imageCaptionAssistantService\.generateTurn\([\s\S]*?idempotencyKey: attempt\.idempotencyKey/);
  assert.match(dialogSource, /onClick=\{\(\) => generateTurn\(state\.retryRequest\)\}/);
  assert.match(dialogSource, /requestVersionRef\.current \+= 1;[\s\S]*?abortControllerRef\.current\?\.abort\(\)/);
});

test("assistant composer submit is isolated from the parent Create Post submit for initial and follow-up turns", () => {
  assert.match(dialogSource, /component="form"\s+onSubmit=\{handleSubmit\}/);
  assert.match(
    dialogSource,
    /function handleSubmit\(event\)\s*\{\s*event\.preventDefault\(\);\s*event\.stopPropagation\(\);\s*generateTurn\(\);\s*\}/,
  );
  assert.match(dialogSource, /state\.conversation\.length \? "Send follow-up" : "Generate caption"/);
  assert.match(
    createPostSource,
    /onSubmit=\{handleSubmit\(handleCreatePost, handleValidationError\)\}/,
  );
});

test("Clear conversation keeps its handler and presents an accessible responsive ghost action", () => {
  assert.match(
    dialogSource,
    /direction="row"[\s\S]*?alignItems="center"[\s\S]*?justifyContent="space-between"[\s\S]*?width: "100%"[\s\S]*?flexWrap: "nowrap"[\s\S]*?flexShrink: 0/,
  );
  assert.match(dialogSource, /flexShrink: 0, whiteSpace: "nowrap"/);
  assert.match(dialogSource, />Conversation<\/Typography>/);
  assert.match(dialogSource, /<Tooltip title="Clear conversation">/);
  assert.match(dialogSource, /variant="outlined"[\s\S]*?aria-label="Clear conversation"/);
  assert.match(dialogSource, /<DeleteSweepRounded \/>/);
  assert.match(dialogSource, /onClick=\{\(\) => dispatch\(\{ type: "clear-conversation" \}\)\}/);
  assert.match(dialogSource, /display: \{ xs: "none", sm: "inline" \}/);
  assert.match(dialogSource, /backgroundColor: "#FFF5F5"/);
});
