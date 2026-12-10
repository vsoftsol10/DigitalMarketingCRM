import { buildImageCaptionFormData } from "../utils/ai/imageCaptionAssistant.js";

export async function postImageCaptionTurn(apiClient, payload, { signal } = {}) {
  const formData = buildImageCaptionFormData(payload);
  const response = await apiClient.post("/ai/captions/chat/", formData, {
    signal,
    // Keep the assistant-specific timeout at 180 seconds for long-running requests.
    timeout: 180_000,
    headers: payload.idempotencyKey
      ? { "Idempotency-Key": payload.idempotencyKey }
      : undefined,
  });
  return response?.data?.data;
}
