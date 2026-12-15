import {
  AddRounded,
  AutoAwesomeRounded,
  CloseRounded,
  DeleteSweepRounded,
  DragIndicatorRounded,
  ImageOutlined,
  MoreVertRounded,
  SendRounded,
  UploadFileRounded,
} from "@mui/icons-material";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogContent,
  DialogTitle,
  Divider,
  FormControl,
  FormControlLabel,
  FormHelperText,
  IconButton,
  InputLabel,
  Menu,
  MenuItem,
  Paper,
  Select,
  Stack,
  Switch,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useEffect, useReducer, useRef, useState } from "react";

import imageCaptionAssistantService from "../../../../services/imageCaptionAssistant.service";
import formatApiErrorMessage from "../../../../utils/apiErrorMessage";
import {
  buildCaptionResultSections,
  buildConversationHistory,
  buildImageCaptionMessage,
  AI_IMAGE_MAX_BYTES,
  AI_IMAGE_MAX_COUNT,
  AI_IMAGE_MAX_TOTAL_BYTES,
  captureCaptionPreferences,
  claimCaptionRequest,
  canSubmitCaptionRequest,
  createCaptionIdempotencyKey,
  createImageCaptionInitialState,
  createCaptionImageRecord,
  formatCaptionForCreatePost,
  getChangedCaptionPreferences,
  imageCaptionAssistantReducer,
  releaseCaptionRequest,
  revokeImagePreviewUrls,
  resolveEffectiveHashtagCount,
  revokePreviewUrl,
  validateImageSelection,
  validateImageFile,
} from "../../../../utils/ai/imageCaptionAssistant";
import { postAlertSx, postPrimaryButtonSx, postSecondaryButtonSx } from "../postUiSx";

const TONE_OPTIONS = [
  ["PROFESSIONAL", "Professional"],
  ["FRIENDLY", "Friendly"],
  ["CASUAL", "Casual"],
  ["PROMOTIONAL", "Promotional"],
  ["FUNNY", "Funny"],
  ["INSPIRATIONAL", "Inspirational"],
];
const LENGTH_OPTIONS = [
  ["SHORT", "Short"],
  ["MEDIUM", "Medium"],
  ["LONG", "Long"],
];
const HASHTAG_PREFERENCES = [
  ["RELEVANT", "Relevant to the post"],
  ["BROAD_REACH", "Broader reach"],
  ["BRAND_FOCUSED", "Brand focused"],
];
const HASHTAG_COUNTS = [1, 3, 5, 10, 15, 20, 30];
const DEFAULT_IMAGE_PROMPT = "Analyze this image and create a professional social media caption.";

const dialogPaperSx = {
  border: "1px solid #E2E8F0",
  borderRadius: { xs: "16px", sm: "20px" },
  background: "#FFFFFF",
  boxShadow: "0 20px 60px rgba(30, 45, 85, 0.2)",
  display: "flex",
  flexDirection: "column",
  height: { xs: "calc(100dvh - 16px)", sm: "88vh" },
  maxHeight: { xs: "calc(100dvh - 16px)", sm: "90vh" },
  width: { xs: "calc(100vw - 16px)", sm: "min(1100px, calc(100vw - 64px))" },
  maxWidth: { xs: "calc(100vw - 16px)", sm: "min(1100px, calc(100vw - 64px))" },
  boxSizing: "border-box",
};

function formatBytes(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

function displayUserMessage(message) {
  return String(message || "").trim() || DEFAULT_IMAGE_PROMPT;
}

export default function ImageCaptionAssistantDialog({ onUseCaption }) {
  const [state, dispatch] = useReducer(
    imageCaptionAssistantReducer,
    undefined,
    createImageCaptionInitialState,
  );
  const [uploadMenuAnchor, setUploadMenuAnchor] = useState(null);
  const [dragOverImageId, setDragOverImageId] = useState(null);
  const fileInputRef = useRef(null);
  const draggedImageIndexRef = useRef(null);
  const previewUrlsRef = useRef(new Set());
  const replaceImagesRef = useRef(false);
  const imageIdRef = useRef(0);
  const abortControllerRef = useRef(null);
  const requestVersionRef = useRef(0);
  const inFlightRequestRef = useRef(null);
  const conversationEndRef = useRef(null);

  useEffect(() => () => {
    requestVersionRef.current += 1;
    inFlightRequestRef.current = null;
    abortControllerRef.current?.abort();
    revokeImagePreviewUrls(
      Array.from(previewUrlsRef.current, (previewUrl) => ({ previewUrl })),
    );
    previewUrlsRef.current.clear();
  }, []);

  useEffect(() => {
    conversationEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [state.conversation, state.loading]);

  function openDialog() {
    dispatch({ type: "open" });
  }

  function closeDialog() {
    requestVersionRef.current += 1;
    inFlightRequestRef.current = null;
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    setUploadMenuAnchor(null);
    draggedImageIndexRef.current = null;
    setDragOverImageId(null);
    revokeAllPreviewUrls();
    dispatch({ type: "close" });
    if (fileInputRef.current) fileInputRef.current.value = "";
  }

  function revokeManagedPreviewUrl(previewUrl) {
    if (!previewUrlsRef.current.has(previewUrl)) return;
    revokePreviewUrl(previewUrl);
    previewUrlsRef.current.delete(previewUrl);
  }

  function revokeAllPreviewUrls() {
    revokeImagePreviewUrls(
      Array.from(previewUrlsRef.current, (previewUrl) => ({ previewUrl })),
    );
    previewUrlsRef.current.clear();
  }

  function openImagePicker({ replace = false } = {}) {
    replaceImagesRef.current = replace;
    fileInputRef.current?.click();
  }

  function handleImageSelection(event) {
    const files = Array.from(event.target.files || []);
    event.target.value = "";
    if (!files.length) {
      replaceImagesRef.current = false;
      return;
    }

    const replace = replaceImagesRef.current;
    replaceImagesRef.current = false;
    const validation = validateImageSelection(files, replace ? [] : state.images);
    if (!validation.valid) {
      dispatch({ type: "file-selection-error", error: validation.error });
      return;
    }

    const selectedImages = [];
    try {
      for (const file of files) {
        const previewUrl = URL.createObjectURL(file);
        previewUrlsRef.current.add(previewUrl);
        selectedImages.push(createCaptionImageRecord({
          id: `caption-image-${++imageIdRef.current}`,
          file,
          previewUrl,
        }));
      }
    } catch {
      selectedImages.forEach((image) => revokeManagedPreviewUrl(image.previewUrl));
      dispatch({
        type: "file-selection-error",
        error: "The image preview could not be created. Please choose the image again.",
      });
      return;
    }

    if (replace) {
      revokeImagePreviewUrls(state.images, revokeManagedPreviewUrl);
    }
    dispatch({ type: "images-selected", images: selectedImages, replace });
  }

  function handlePreviewLoad(imageId, event) {
    const { naturalWidth, naturalHeight } = event.currentTarget;
    const image = state.images.find(({ id }) => id === imageId);
    if (!image) return;
    const validation = validateImageFile(image.file, {
      width: naturalWidth,
      height: naturalHeight,
    });
    dispatch({
      type: "image-validated",
      id: imageId,
      width: naturalWidth,
      height: naturalHeight,
      valid: validation.valid,
      error: validation.error,
    });
  }

  function handlePreviewError(imageId) {
    dispatch({
      type: "image-validated",
      id: imageId,
      valid: false,
      width: null,
      height: null,
      error: "This image could not be read. Choose a valid JPEG, PNG, or WEBP image.",
    });
  }

  function removeImage(image) {
    revokeManagedPreviewUrl(image.previewUrl);
    dispatch({ type: "image-removed", id: image.id });
  }

  function reorderImage(from, to) {
    if (
      !Number.isInteger(from)
      || !Number.isInteger(to)
      || from < 0
      || to < 0
      || from >= state.images.length
      || to >= state.images.length
      || from === to
    ) {
      return;
    }
    dispatch({ type: "image-reordered", from, to });
  }

  function moveImage(index, offset) {
    reorderImage(index, index + offset);
  }

  function handleImageDragStart(index, event) {
    draggedImageIndexRef.current = index;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", String(index));
  }

  function handleImageDragOver(imageId, event) {
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    setDragOverImageId(imageId);
  }

  function handleImageDrop(targetIndex, event) {
    event.preventDefault();
    const storedIndex = event.dataTransfer.getData("text/plain");
    const sourceIndex = draggedImageIndexRef.current ?? Number.parseInt(storedIndex, 10);
    if (Number.isInteger(sourceIndex)) reorderImage(sourceIndex, targetIndex);
    draggedImageIndexRef.current = null;
    setDragOverImageId(null);
  }

  function handleImageDragEnd() {
    draggedImageIndexRef.current = null;
    setDragOverImageId(null);
  }

  function handleReorderKeyDown(index, event) {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      moveImage(index, -1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      moveImage(index, 1);
    }
  }

  function canSubmitCurrentTurn(message = state.prompt) {
    const currentPreferences = captureCaptionPreferences(state);
    const changedPreferences = state.currentResult
      ? getChangedCaptionPreferences(currentPreferences, state.appliedPreferences)
      : {};
    return canSubmitCaptionRequest({
      imageFile: state.images[0]?.file || null,
      imageReady: state.images.length > 0 && state.images.every((image) => image.ready),
      message,
      loading: state.loading,
      hasPreviousResult: Boolean(state.currentResult),
      hasPreferenceChanges: Object.keys(changedPreferences).length > 0,
      requestInFlight: false,
    });
  }

  async function generateTurn(retryRequest = null) {
    if (inFlightRequestRef.current !== null) return;

    let attempt = retryRequest;
    if (!attempt) {
      const visibleMessage = state.prompt;
      if (!canSubmitCurrentTurn(visibleMessage)) return;

      const settingsSnapshot = captureCaptionPreferences(state);
      const isFollowUp = Boolean(state.currentResult);
      const changedPreferences = isFollowUp
        ? getChangedCaptionPreferences(settingsSnapshot, state.appliedPreferences)
        : null;
      const countResolution = resolveEffectiveHashtagCount({
        message: visibleMessage,
        selectedCount: state.hashtagCount,
        previouslyAppliedPreferences: state.appliedPreferences,
        previouslyAppliedCount: state.appliedHashtagCount,
        maxCount: HASHTAG_COUNTS.at(-1),
      });
      if (countResolution.error) {
        dispatch({
          type: "request-failed",
          error: countResolution.error,
          message: null,
        });
        return;
      }

      const preferencesForMessage = changedPreferences
        ? { ...changedPreferences }
        : null;
      if (countResolution.explicit && preferencesForMessage) {
        delete preferencesForMessage.hashtagCount;
      } else if (preferencesForMessage && Object.hasOwn(preferencesForMessage, "hashtagCount")) {
        preferencesForMessage.hashtagCount = countResolution.count;
      }

      const requestMessage = buildImageCaptionMessage({
        message: visibleMessage,
        tone: state.tone,
        length: state.length,
        includeEmoji: state.includeEmoji,
        hashtagPreference: state.hashtagPreference,
        hasImage: state.images.length > 0,
        isFollowUp,
        changedPreferences: preferencesForMessage,
      });
      const history = buildConversationHistory(state.conversation);
      let idempotencyKey;
      try {
        idempotencyKey = createCaptionIdempotencyKey();
      } catch (keyError) {
        dispatch({
          type: "request-failed",
          error: keyError.message,
          message: visibleMessage,
        });
        return;
      }

      attempt = {
        idempotencyKey,
        imageFiles: state.images.map((image) => image.file),
        imageReady: state.images.length > 0 && state.images.every((image) => image.ready),
        rawMessage: visibleMessage,
        requestMessage,
        messages: history,
        hashtagCount: countResolution.count,
        previousResult: state.currentResult,
        settingsSnapshot,
        effectiveHashtagCount: countResolution.count,
        hasPreferenceChanges: Object.keys(changedPreferences || {}).length > 0,
      };
    }

    const controller = new AbortController();
    const requestVersion = ++requestVersionRef.current;
    if (!claimCaptionRequest(inFlightRequestRef, requestVersion)) return;
    abortControllerRef.current = controller;
    dispatch({ type: "request-started" });

    try {
      const result = await imageCaptionAssistantService.generateTurn(
        {
          imageFiles: attempt.imageFiles,
          message: attempt.requestMessage,
          messages: attempt.messages,
          hashtagCount: attempt.hashtagCount,
          previousResult: attempt.previousResult,
          idempotencyKey: attempt.idempotencyKey,
        },
        { signal: controller.signal },
      );

      if (requestVersion !== requestVersionRef.current) return;
      if (!result || typeof result.caption !== "string" || !Array.isArray(result.hashtags)) {
        throw new Error("The AI returned an invalid response. Please try again.");
      }

      dispatch({
        type: "request-succeeded",
        turn: {
          displayMessage: attempt.rawMessage.trim()
            ? displayUserMessage(attempt.rawMessage)
            : (attempt.previousResult ? null : displayUserMessage(attempt.rawMessage)),
          requestMessage: attempt.requestMessage,
          result,
        },
        appliedPreferences: attempt.settingsSnapshot,
        effectiveHashtagCount: attempt.effectiveHashtagCount,
      });
    } catch (requestError) {
      if (controller.signal.aborted || requestVersion !== requestVersionRef.current) return;
      dispatch({
        type: "request-failed",
        error: formatApiErrorMessage(requestError, {
          fallback: "Unable to generate a caption from this request. Please try again.",
        }),
        message: attempt.rawMessage,
        retryRequest: attempt,
      });
    } finally {
      releaseCaptionRequest(inFlightRequestRef, requestVersion);
      if (requestVersion === requestVersionRef.current) {
        abortControllerRef.current = null;
      }
    }
  }

  function handleSubmit(event) {
    event.preventDefault();
    event.stopPropagation();
    generateTurn();
  }

  function applyCaptionToPost(result) {
    const caption = formatCaptionForCreatePost(result);
    if (caption) onUseCaption?.(caption);
  }

  return (
    <>
      <Button
        type="button"
        size="small"
        variant="outlined"
        aria-label="Open image caption assistant"
        startIcon={<AutoAwesomeRounded />}
        onClick={openDialog}
        sx={{
          minHeight: 40,
          px: 1.5,
          borderColor: "#D9D2FA",
          borderRadius: "11px",
          backgroundColor: "#F7F5FF",
          color: "#5B3CC4",
          fontSize: 13,
          fontWeight: 650,
          textTransform: "none",
          whiteSpace: "nowrap",
          "&:hover": {
            borderColor: "#BEB2F2",
            backgroundColor: "#F0ECFF",
          },
        }}
      >
        AI Caption
      </Button>

      <Dialog
        open={state.open}
        onClose={closeDialog}
        fullWidth
        maxWidth="lg"
        scroll="paper"
        aria-labelledby="image-caption-assistant-title"
        PaperProps={{ sx: { ...dialogPaperSx, m: { xs: 1, sm: 2 } } }}
      >
        <DialogTitle
          id="image-caption-assistant-title"
          sx={{ display: "flex", flexShrink: 0, alignItems: "center", justifyContent: "space-between", gap: 2, px: { xs: 2, sm: 3 }, py: { xs: 1.5, sm: 2 } }}
        >
          <Box>
            <Typography sx={{ color: "#17294D", fontWeight: 700, fontSize: 18 }}>
              Image Caption Assistant
            </Typography>
            <Typography sx={{ mt: 0.25, color: "#71809F", fontSize: 13 }}>
              Your selected image order is preserved and sent with each turn.
            </Typography>
          </Box>
          <IconButton aria-label="Close image caption assistant" onClick={closeDialog}>
            <CloseRounded />
          </IconButton>
        </DialogTitle>
        <Divider />
        <DialogContent sx={{ px: { xs: 1.5, sm: 2.5 }, py: 1.75, minHeight: 0, flex: 1, overflowY: "auto" }}>
          <Stack spacing={1.75}>
            <Paper variant="outlined" sx={{ p: { xs: 1.25, sm: 1.75 }, borderColor: "#E1E7F0", borderRadius: 2.5, backgroundColor: "#FCFCFE" }}>
              <input
                ref={fileInputRef}
                hidden
                type="file"
                multiple
                accept=".jpg,.jpeg,.png,.webp,image/jpeg,image/jpg,image/png,image/webp"
                onChange={handleImageSelection}
                aria-label="Choose carousel images for caption assistant"
              />
              {state.images.length ? (
                <Stack spacing={1.25}>
                  <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
                    <Box>
                      <Typography sx={{ color: "#243858", fontWeight: 650 }}>
                        {state.images.length} of {AI_IMAGE_MAX_COUNT} images selected
                      </Typography>
                      <Typography sx={{ mt: 0.25, color: "#71809F", fontSize: 12 }}>
                        Combined size {formatBytes(state.images.reduce((total, image) => total + image.file.size, 0))} / {formatBytes(AI_IMAGE_MAX_TOTAL_BYTES)}
                      </Typography>
                    </Box>
                    <Stack direction="row" spacing={0.25} alignItems="center">
                      <Tooltip title="Add images">
                        <span>
                          <IconButton
                            size="small"
                            aria-label="Add images"
                            disabled={state.loading || state.images.length >= AI_IMAGE_MAX_COUNT}
                            onClick={() => openImagePicker()}
                            sx={{
                              width: { xs: 40, sm: 36 },
                              height: { xs: 40, sm: 36 },
                              border: "1px solid #D8DEEA",
                              borderRadius: "10px",
                              color: "#53627D",
                              backgroundColor: "#FFFFFF",
                              "&:hover": { borderColor: "#B9C4D8", backgroundColor: "#F8FAFC" },
                            }}
                          >
                            <AddRounded fontSize="small" />
                          </IconButton>
                        </span>
                      </Tooltip>
                      <Tooltip title="More image actions">
                        <IconButton
                          size="small"
                          aria-label="More image actions"
                          disabled={state.loading}
                          onClick={(event) => setUploadMenuAnchor(event.currentTarget)}
                          sx={{ width: { xs: 40, sm: 34 }, height: { xs: 40, sm: 34 }, color: "#71809F" }}
                        >
                          <MoreVertRounded fontSize="small" />
                        </IconButton>
                      </Tooltip>
                      <Menu
                        anchorEl={uploadMenuAnchor}
                        open={Boolean(uploadMenuAnchor)}
                        onClose={() => setUploadMenuAnchor(null)}
                        slotProps={{ paper: { sx: { borderRadius: 2, minWidth: 150 } } }}
                      >
                        <MenuItem
                          onClick={() => {
                            setUploadMenuAnchor(null);
                            openImagePicker({ replace: true });
                          }}
                        >
                          <UploadFileRounded fontSize="small" sx={{ mr: 1 }} />
                          Replace all
                        </MenuItem>
                      </Menu>
                    </Stack>
                  </Stack>
                  <Box sx={{ display: "grid", gridTemplateColumns: { xs: "repeat(2, minmax(0, 1fr))", sm: "repeat(3, minmax(0, 1fr))", md: "repeat(4, minmax(0, 1fr))", lg: "repeat(5, minmax(0, 1fr))" }, gap: { xs: 0.75, sm: 1 } }}>
                    {state.images.map((image, index) => (
                      <Paper
                        key={image.id}
                        variant="outlined"
                        onDragOver={(event) => handleImageDragOver(image.id, event)}
                        onDragLeave={(event) => {
                          if (!event.currentTarget.contains(event.relatedTarget)) setDragOverImageId(null);
                        }}
                        onDrop={(event) => handleImageDrop(index, event)}
                        sx={{
                          position: "relative",
                          minWidth: 0,
                          p: { xs: 0.65, sm: 0.8 },
                          borderColor: dragOverImageId === image.id ? "#8B72DB" : "#E1E7F0",
                          borderStyle: dragOverImageId === image.id ? "dashed" : "solid",
                          borderRadius: 2,
                          backgroundColor: dragOverImageId === image.id ? "#F8F6FF" : "#FFFFFF",
                          boxShadow: "0 1px 3px rgba(31, 41, 80, 0.035)",
                          transition: "border-color 120ms ease, background-color 120ms ease, box-shadow 120ms ease",
                          "&:hover, &:focus-within": {
                            borderColor: "#BEB2F2",
                            boxShadow: "0 3px 10px rgba(67, 56, 125, 0.09)",
                          },
                        }}
                      >
                        <Box sx={{ position: "relative", overflow: "hidden", aspectRatio: "4 / 3", borderRadius: 1.25, backgroundColor: "#F1F3F8" }}>
                          <Box
                            component="img"
                            src={image.previewUrl}
                            alt={`Carousel slide ${index + 1} preview`}
                            onLoad={(event) => handlePreviewLoad(image.id, event)}
                            onError={() => handlePreviewError(image.id)}
                            sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "cover" }}
                          />
                          <Tooltip title="Remove image">
                            <span>
                              <IconButton
                                size="small"
                                aria-label={`Remove image ${index + 1}`}
                                disabled={state.loading}
                                onClick={() => removeImage(image)}
                                sx={{
                                  position: "absolute",
                                  top: 4,
                                  right: 4,
                                  width: { xs: 40, sm: 26 },
                                  height: { xs: 40, sm: 26 },
                                  color: "#334155",
                                  backgroundColor: "rgba(255, 255, 255, 0.94)",
                                  border: "1px solid rgba(226, 232, 240, 0.9)",
                                  boxShadow: "0 1px 4px rgba(15, 23, 42, 0.12)",
                                  "&:hover": { color: "#B42336", backgroundColor: "#FFFFFF" },
                                  "&.Mui-disabled": { backgroundColor: "rgba(255, 255, 255, 0.8)" },
                                }}
                              >
                                <CloseRounded sx={{ fontSize: 17 }} />
                              </IconButton>
                            </span>
                          </Tooltip>
                        </Box>
                        <Typography sx={{ mt: 0.5, color: "#243858", fontSize: 11.5, fontWeight: 700 }}>
                          Slide {index + 1}
                        </Typography>
                        <Tooltip title={image.file.name} placement="top">
                          <Typography sx={{ mt: 0.1, minWidth: 0, color: "#52637F", fontSize: 11, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {image.file.name}
                          </Typography>
                        </Tooltip>
                        <Typography sx={{ mt: 0.1, color: "#71809F", fontSize: 10, lineHeight: 1.35, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }} title={`${formatBytes(image.file.size)}${image.width && image.height ? ` · ${image.width} × ${image.height}` : ""}`}>
                          {formatBytes(image.file.size)}{image.width && image.height ? ` · ${image.width} × ${image.height}` : ""}
                        </Typography>
                        {image.error && <FormHelperText error sx={{ mx: 0 }}>{image.error}</FormHelperText>}
                        <Stack direction="row" justifyContent="flex-end" sx={{ mt: 0.1 }}>
                          <Tooltip title="Drag to reorder · Use left/right arrow keys">
                            <IconButton
                              size="small"
                              aria-label={`Reorder slide ${index + 1}; use left and right arrow keys to move`}
                              disabled={state.loading}
                              draggable={!state.loading}
                              onDragStart={(event) => handleImageDragStart(index, event)}
                              onDragEnd={handleImageDragEnd}
                              onKeyDown={(event) => handleReorderKeyDown(index, event)}
                              sx={{
                                width: { xs: 40, sm: 28 },
                                height: { xs: 40, sm: 26 },
                                color: "#8290A8",
                                cursor: state.loading ? "default" : "grab",
                                "&:active": { cursor: "grabbing" },
                              }}
                            >
                              <DragIndicatorRounded sx={{ fontSize: 17 }} />
                            </IconButton>
                          </Tooltip>
                        </Stack>
                      </Paper>
                    ))}
                  </Box>
                  <Typography sx={{ color: "#71809F", fontSize: 11.5, lineHeight: 1.45 }}>
                    JPEG, PNG, or WEBP · Up to {AI_IMAGE_MAX_COUNT} images · Maximum {formatBytes(AI_IMAGE_MAX_BYTES)} each · {formatBytes(AI_IMAGE_MAX_TOTAL_BYTES)} combined · 20 megapixels · 8,000 px per side
                  </Typography>
                </Stack>
              ) : (
                <Stack alignItems="center" spacing={0.75} sx={{ py: { xs: 2, sm: 2.5 }, px: 1.5, textAlign: "center", border: "1px dashed #CFC9E8", borderRadius: 2, backgroundColor: "#FAF9FF" }}>
                  <ImageOutlined sx={{ color: "#7B61E8", fontSize: 32 }} />
                  <Typography sx={{ color: "#263957", fontWeight: 650 }}>
                    Choose images for a carousel caption
                  </Typography>
                  <Typography sx={{ color: "#71809F", fontSize: 13 }}>
                    JPEG, PNG, or WEBP. Up to {AI_IMAGE_MAX_COUNT} images, {formatBytes(AI_IMAGE_MAX_BYTES)} each, {formatBytes(AI_IMAGE_MAX_TOTAL_BYTES)} combined, 20 megapixels, and 8,000 px per side.
                  </Typography>
                  <Button
                    variant="outlined"
                    startIcon={<UploadFileRounded />}
                    disabled={state.loading}
                    onClick={() => openImagePicker()}
                    sx={postSecondaryButtonSx}
                  >
                    Choose images
                  </Button>
                </Stack>
              )}
              {state.imageError && (
                <FormHelperText error sx={{ mx: 0, mt: 1 }}>{state.imageError}</FormHelperText>
              )}
            </Paper>

            <Box sx={{ display: "grid", gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))", md: "repeat(3, minmax(0, 1fr))" }, gap: 1.25 }}>
              <FormControl size="small" fullWidth>
                <InputLabel id="image-caption-tone-label">Tone</InputLabel>
                <Select labelId="image-caption-tone-label" label="Tone" value={state.tone} onChange={(event) => dispatch({ type: "set-field", field: "tone", value: event.target.value })}>
                  {TONE_OPTIONS.map(([value, label]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
                </Select>
              </FormControl>
              <FormControl size="small" fullWidth>
                <InputLabel id="image-caption-length-label">Caption length</InputLabel>
                <Select labelId="image-caption-length-label" label="Caption length" value={state.length} onChange={(event) => dispatch({ type: "set-field", field: "length", value: event.target.value })}>
                  {LENGTH_OPTIONS.map(([value, label]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
                </Select>
              </FormControl>
              <FormControl size="small" fullWidth>
                <InputLabel id="image-caption-hashtag-style-label">Hashtag preference</InputLabel>
                <Select labelId="image-caption-hashtag-style-label" label="Hashtag preference" value={state.hashtagPreference} onChange={(event) => dispatch({ type: "set-field", field: "hashtagPreference", value: event.target.value })}>
                  {HASHTAG_PREFERENCES.map(([value, label]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
                </Select>
              </FormControl>
              <FormControl size="small" fullWidth>
                <InputLabel id="image-caption-hashtag-count-label">Hashtag count</InputLabel>
                <Select labelId="image-caption-hashtag-count-label" label="Hashtag count" value={state.hashtagCount} onChange={(event) => dispatch({ type: "set-field", field: "hashtagCount", value: event.target.value })}>
                  {HASHTAG_COUNTS.map((count) => <MenuItem key={count} value={count}>{count}</MenuItem>)}
                </Select>
              </FormControl>
              <FormControlLabel
                control={<Switch checked={state.includeEmoji} onChange={(event) => dispatch({ type: "set-field", field: "includeEmoji", value: event.target.checked })} />}
                label="Use emojis"
                sx={{ gridColumn: { sm: "1 / -1", md: "auto" }, color: "#435575", ml: 0, minHeight: 40 }}
              />
            </Box>

            {state.conversation.length > 0 && (
              <Stack spacing={1.25}>
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  sx={{
                    display: "flex",
                    width: "100%",
                    minWidth: 0,
                    minHeight: 36,
                    flexWrap: "nowrap",
                    flexShrink: 0,
                    gap: 1,
                  }}
                >
                  <Typography sx={{ color: "#243858", fontWeight: 700, fontSize: 14, flexShrink: 0, whiteSpace: "nowrap" }}>Conversation</Typography>
                  <Tooltip title="Clear conversation">
                    <Button
                      size="small"
                      variant="outlined"
                      aria-label="Clear conversation"
                      disabled={state.loading}
                      onClick={() => dispatch({ type: "clear-conversation" })}
                      startIcon={<DeleteSweepRounded />}
                      sx={{
                        minWidth: { xs: 34, sm: 0 },
                        minHeight: { xs: 40, sm: 34 },
                        flexShrink: 0,
                        whiteSpace: "nowrap",
                        px: { xs: 0, sm: 1.1 },
                        borderColor: "#E1E6EF",
                        borderRadius: "10px",
                        color: "#66758F",
                        backgroundColor: "#FFFFFF",
                        textTransform: "none",
                        fontSize: 12,
                        fontWeight: 600,
                        "& .MuiButton-startIcon": {
                          mr: { xs: 0, sm: 0.75 },
                          ml: { xs: 0, sm: -0.25 },
                        },
                        "&:hover": {
                          borderColor: "#F2C5C9",
                          color: "#B42336",
                          backgroundColor: "#FFF5F5",
                        },
                      }}
                    >
                      <Box component="span" sx={{ display: { xs: "none", sm: "inline" } }}>
                        Clear conversation
                      </Box>
                    </Button>
                  </Tooltip>
                </Stack>
                {state.conversation.map((turn, index) => (
                  <Stack key={`${index}-${turn.result.caption.slice(0, 16)}`} spacing={1}>
                    {turn.displayMessage && (
                      <Paper elevation={0} sx={{ alignSelf: "flex-end", maxWidth: { xs: "96%", sm: "82%" }, px: 1.5, py: 1.25, border: "1px solid #E4DFFF", borderRadius: "16px 16px 5px 16px", bgcolor: "#F5F2FF", color: "#35236F", overflowWrap: "anywhere" }}>
                        <Typography sx={{ whiteSpace: "pre-wrap", fontSize: 13.5, lineHeight: 1.55 }}>{turn.displayMessage}</Typography>
                      </Paper>
                    )}
                    <Paper variant="outlined" sx={{ p: { xs: 1.25, sm: 1.75 }, borderColor: "#E4E8F0", borderRadius: "16px 16px 16px 5px", backgroundColor: "#FFFFFF", boxShadow: "0 2px 8px rgba(34, 48, 82, 0.035)" }}>
                      <Stack direction="row" spacing={0.75} alignItems="center" sx={{ mb: 1.25, color: "#6748CB" }}>
                        <AutoAwesomeRounded sx={{ fontSize: 16 }} />
                        <Typography sx={{ color: "#465675", fontSize: 12, fontWeight: 700 }}>AI Caption</Typography>
                      </Stack>
                      {turn.result?.clarification_required ? (
                        <Alert severity="info" sx={postAlertSx}>
                          {turn.result.clarification_question}
                        </Alert>
                      ) : (
                      <Stack spacing={1.5}>
                        {buildCaptionResultSections(turn.result).map((section) => {
                          if (section.type !== "caption" && section.type !== "hashtags") return null;

                          if (section.type === "warnings") {
                            return (
                              <Alert key={section.type} severity="warning" sx={postAlertSx}>
                                <Stack spacing={0.25}>{section.warnings.map((warning, warningIndex) => <Typography key={`${warningIndex}-${warning}`} component="div" sx={{ fontSize: 12.5 }}>{warning}</Typography>)}</Stack>
                              </Alert>
                            );
                          }

                          return (
                            <Box key={section.type} sx={{ p: section.type === "caption" ? { xs: 1.25, sm: 1.5 } : 0, borderRadius: section.type === "caption" ? 2 : 0, backgroundColor: section.type === "caption" ? "#F8FAFC" : "transparent" }}>
                              <Typography sx={{ color: "#71809F", fontSize: 10.5, fontWeight: 700, letterSpacing: ".07em", textTransform: "uppercase" }}>
                                {section.label}
                              </Typography>
                              {section.type === "extracted_info" || section.type === "prompt_info" ? (
                                <Stack spacing={0.35} sx={{ mt: 0.5 }}>
                                  {section.category && (
                                    <Typography sx={{ color: "#71809F", fontSize: 11.5 }}>
                                      {section.category}
                                    </Typography>
                                  )}
                                  {section.groups.map((group, groupIndex) => (
                                    <Box key={`${group.heading}-${groupIndex}`}>
                                      {group.heading && (
                                        <Typography sx={{ color: "#52637F", fontSize: 12.5, fontWeight: 700, mt: 0.35 }}>
                                          {group.heading}
                                        </Typography>
                                      )}
                                      <Stack spacing={0.35}>
                                        {group.items.map((item, itemIndex) => (
                                          <Typography key={`${item.label}-${itemIndex}`} sx={{ color: "#52637F", fontSize: 12.5 }}>
                                            <Box component="span" sx={{ fontWeight: 700 }}>{item.label}: </Box>{item.value}
                                          </Typography>
                                        ))}
                                      </Stack>
                                    </Box>
                                  ))}
                                </Stack>
                              ) : (
                                <Typography
                                  sx={{
                                    mt: 0.4,
                                    color: section.type === "hashtags" ? "#5968C8" : "#263957",
                                    fontSize: section.type === "hashtags" ? 13 : 14,
                                    whiteSpace: section.type === "caption" ? "pre-wrap" : undefined,
                                    overflowWrap: section.type === "caption" || section.type === "hashtags" ? "anywhere" : undefined,
                                    lineHeight: 1.6,
                                  }}
                                >
                                  {section.value}
                                </Typography>
                              )}
                            </Box>
                          );
                        })}
                        <Box>
                          <Button size="small" variant="outlined" onClick={() => applyCaptionToPost(turn.result)} sx={{ ...postSecondaryButtonSx, mt: 0.25 }}>
                            Use Caption
                          </Button>
                        </Box>
                      </Stack>
                      )}
                    </Paper>
                  </Stack>
                ))}
                <Box ref={conversationEndRef} />
              </Stack>
            )}

            {state.conversation.length === 0 && !state.error && (
              <Paper variant="outlined" sx={{ display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", minHeight: { xs: 100, sm: 120 }, px: 2, py: 2.5, borderStyle: "dashed", borderColor: "#E1E5EF", borderRadius: 2.5, backgroundColor: "#FCFCFE", textAlign: "center" }}>
                <AutoAwesomeRounded sx={{ color: "#8068D2", fontSize: 22, mb: 0.5 }} />
                <Typography sx={{ color: "#33415D", fontSize: 13.5, fontWeight: 650 }}>
                  Your caption conversation will appear here
                </Typography>
                <Typography sx={{ mt: 0.35, color: "#71809F", fontSize: 12.5 }}>
                  Choose images or enter a prompt to get started.
                </Typography>
              </Paper>
            )}

            {state.loading && (
              <Paper
                role="status"
                variant="outlined"
                sx={{ display: "flex", alignItems: "center", gap: 1.25, p: 1.5, borderColor: "#E5E1F4", borderRadius: 2, backgroundColor: "#FBFAFF" }}
              >
                <CircularProgress size={18} sx={{ color: "#7659D6" }} />
                <Typography sx={{ color: "#52617D", fontSize: 13 }}>
                  Creating your caption…
                </Typography>
              </Paper>
            )}

            {state.error && (
              <Alert severity="error" sx={postAlertSx} action={state.retryRequest !== null ? (
                <Button color="inherit" size="small" onClick={() => generateTurn(state.retryRequest)} disabled={state.loading}>
                  Retry
                </Button>
              ) : undefined}>
                {state.error}
              </Alert>
            )}

            <Box
              component="form"
              onSubmit={handleSubmit}
              sx={{
                position: "sticky",
                bottom: 0,
                zIndex: 1,
                pt: 1.25,
                pb: 0.25,
                backgroundColor: "rgba(255, 255, 255, 0.97)",
                borderTop: "1px solid #E7EAF2",
              }}
            >
              <Box sx={{ p: { xs: 0.75, sm: 1 }, border: "1px solid #E1E6EF", borderRadius: 2.5, backgroundColor: "#F8FAFC" }}>
                <TextField
                  fullWidth
                  multiline
                  minRows={2}
                  maxRows={5}
                  label={state.conversation.length ? "Ask a follow-up" : "Optional prompt"}
                  placeholder={state.conversation.length ? "Ask about the image or refine the caption..." : "What should the caption focus on?"}
                  value={state.prompt}
                  onChange={(event) => dispatch({ type: "set-field", field: "prompt", value: event.target.value })}
                  inputProps={{ maxLength: 1_600 }}
                  disabled={state.loading}
                  helperText={state.images.length
                    ? (state.conversation.length ? "The same ordered images are included again for this follow-up." : "You can generate a caption without adding a prompt.")
                    : "Enter a prompt or Reel script, or upload an image to generate a caption."}
                  sx={{ "& .MuiOutlinedInput-root": { borderRadius: 1.75, backgroundColor: "#FFFFFF" } }}
                />
                <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="flex-end" sx={{ mt: 0.75 }}>
                  <Button
                    type="submit"
                    variant="contained"
                    startIcon={state.loading ? <CircularProgress size={17} color="inherit" /> : <SendRounded />}
                    disabled={!canSubmitCurrentTurn()}
                    sx={{ ...postPrimaryButtonSx, minWidth: { xs: "100%", sm: 180 }, ml: { sm: "auto" } }}
                  >
                    {state.loading ? "Generating…" : state.conversation.length ? "Send follow-up" : "Generate caption"}
                  </Button>
                </Stack>
              </Box>
            </Box>
          </Stack>
        </DialogContent>
      </Dialog>
    </>
  );
}
