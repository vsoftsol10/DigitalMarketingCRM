import axios from "axios";

import api from "../api/axios";

const R2_UPLOAD_TIMEOUT = 300000;
const R2_COMPLETION_REQUEST_TIMEOUT = 30000;
const R2_STATUS_REQUEST_TIMEOUT = 30000;
const R2_POLL_INTERVAL_INITIAL_MS = 1500;
const R2_POLL_INTERVAL_MAX_MS = 8000;
const R2_POLL_MAX_DURATION_MS = 30 * 60 * 1000;

// A separate client keeps Django's JWT request interceptor out of R2 PUTs.
const r2Http = axios.create({
  timeout: R2_UPLOAD_TIMEOUT,
  withCredentials: false,
});

r2Http.interceptors.request.use((config) => {
  if (config.headers) {
    config.headers.delete?.("Authorization");
    config.headers.delete?.("authorization");
    delete config.headers.Authorization;
    delete config.headers.authorization;
  }
  config.withCredentials = false;
  return config;
});

const requireData = (response, fallbackMessage) => {
  if (!response?.data?.success) {
    throw new Error(response?.data?.message || fallbackMessage);
  }
  return response.data.data;
};

function getOrganizationUploadPath(organizationId) {
  if (!organizationId) {
    throw new Error("Organization ID is required for media upload.");
  }
  return `/media/organizations/${encodeURIComponent(organizationId)}/upload-sessions/`;
}

function normalizeCompletion(data, uploadId) {
  if (
    !data
    || data.status !== "COMPLETED"
    || data.upload_id !== uploadId
    || typeof data.public_url !== "string"
    || !data.public_url.startsWith("https://")
    || !data.metadata
    || typeof data.metadata !== "object"
    || Array.isArray(data.metadata)
  ) {
    throw new Error("The R2 upload could not be verified by the server.");
  }

  return {
    upload_id: data.upload_id,
    public_url: data.public_url,
    file_size: data.file_size,
    metadata: data.metadata,
    status: data.status,
  };
}

function delay(milliseconds, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const error = new Error("Upload status polling was cancelled.");
      error.name = "AbortError";
      reject(error);
      return;
    }

    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, milliseconds);
    const onAbort = () => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      const error = new Error("Upload status polling was cancelled.");
      error.name = "AbortError";
      reject(error);
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function failedUploadError(data) {
  const error = new Error(
    data?.error?.message || "Video inspection failed. Retry verification or upload again.",
  );
  error.uploadStatus = "FAILED";
  error.retryable = Boolean(data?.error?.retryable);
  error.errorCode = data?.error?.code || "VIDEO_INSPECTION_FAILED";
  return error;
}

const r2PostMediaUploadService = {
  async createUploadSession(organizationId, file, { signal } = {}) {
    if (!file?.name || !file?.type || !Number.isSafeInteger(file.size) || file.size < 1) {
      throw new Error("Choose a supported media file before uploading.");
    }

    const response = await api.post(
      getOrganizationUploadPath(organizationId),
      {
        filename: file.name,
        content_type: file.type,
        file_size: file.size,
      },
      { signal },
    );
    const session = requireData(response, "Unable to start the R2 upload.");

    if (
      !session.upload_id
      || !session.upload_url
      || session.method !== "PUT"
      || !session.headers
      || typeof session.headers !== "object"
    ) {
      throw new Error("The server returned an invalid R2 upload session.");
    }

    let uploadUrl;
    try {
      uploadUrl = new URL(session.upload_url);
    } catch {
      throw new Error("The server returned an invalid R2 upload URL.");
    }
    if (uploadUrl.protocol !== "https:" || uploadUrl.username || uploadUrl.password) {
      throw new Error("The server returned an insecure R2 upload URL.");
    }

    const contentTypeHeader = Object.keys(session.headers).find(
      (name) => name.toLowerCase() === "content-type",
    );
    if (session.headers[contentTypeHeader] !== file.type) {
      throw new Error("The R2 upload session does not match the selected file type.");
    }

    return session;
  },

  async uploadBinary(session, file, { onProgress, signal } = {}) {
    const headers = Object.fromEntries(
      Object.entries(session.headers || {}).filter(
        ([name]) => name.toLowerCase() === "content-type",
      ),
    );
    let reportedBytes = 0;
    let reportedTotal = file.size;

    await r2Http.put(session.upload_url, file, {
      headers,
      signal,
      timeout: R2_UPLOAD_TIMEOUT,
      withCredentials: false,
      onUploadProgress: (event) => {
        const eventTotal = Number(event.total);
        reportedTotal = Number.isFinite(eventTotal) && eventTotal > 0
          ? eventTotal
          : file.size;
        const loaded = Math.min(
          reportedTotal,
          Math.max(0, Number(event.loaded) || 0),
        );
        reportedBytes = Math.max(reportedBytes, loaded);
        onProgress?.(reportedBytes, reportedTotal);
      },
    });

    // Only report a completed transfer after the PUT itself has succeeded.
    onProgress?.(reportedTotal, reportedTotal);
  },

  async requestCompletion(organizationId, uploadId, { signal, timeout } = {}) {
    if (!uploadId) {
      throw new Error("R2 upload session ID is required for status lookup.");
    }
    const response = await api.post(
      `${getOrganizationUploadPath(organizationId)}complete/`,
      { upload_id: uploadId },
      { timeout: timeout || R2_COMPLETION_REQUEST_TIMEOUT, signal },
    );
    return requireData(response, "Unable to start R2 upload verification.");
  },

  async getUploadSessionStatus(organizationId, uploadId, { signal, timeout } = {}) {
    if (!uploadId) {
      throw new Error("R2 upload session ID is required for status lookup.");
    }
    const response = await api.get(
      `${getOrganizationUploadPath(organizationId)}${encodeURIComponent(uploadId)}/status/`,
      { timeout: timeout || R2_STATUS_REQUEST_TIMEOUT, signal },
    );
    return requireData(response, "Unable to retrieve R2 upload status.");
  },

  async pollUntilComplete(
    organizationId,
    uploadId,
    initialState,
    {
      signal,
      pollIntervalMs = R2_POLL_INTERVAL_INITIAL_MS,
      pollIntervalMaxMs = R2_POLL_INTERVAL_MAX_MS,
      maxPollingDurationMs = R2_POLL_MAX_DURATION_MS,
    } = {},
  ) {
    const startedAt = Date.now();
    let interval = pollIntervalMs;
    let state = initialState;

    while (true) {
      if (state?.status === "COMPLETED") {
        return {
          ...normalizeCompletion(state, uploadId),
          upload_session_id: uploadId,
        };
      }
      if (state?.status === "FAILED") {
        throw failedUploadError(state);
      }
      if (state?.status !== "PROCESSING" && state?.status !== "PENDING") {
        throw new Error("The server returned an unknown R2 upload status.");
      }

      const remaining = maxPollingDurationMs - (Date.now() - startedAt);
      if (remaining <= 0) {
        const timeoutError = new Error(
          "Video is still processing. Retry verification to check its status.",
        );
        timeoutError.retryable = true;
        timeoutError.uploadStatus = state.status;
        throw timeoutError;
      }

      await delay(Math.min(interval, remaining), signal);
      const requestRemaining = maxPollingDurationMs - (Date.now() - startedAt);
      if (requestRemaining <= 0) {
        continue;
      }
      state = await r2PostMediaUploadService.getUploadSessionStatus(
        organizationId,
        uploadId,
        { signal, timeout: Math.min(R2_STATUS_REQUEST_TIMEOUT, requestRemaining) },
      );
      interval = Math.min(interval * 2, pollIntervalMaxMs);
    }
  },

  async completeUpload(organizationId, uploadId, { signal, polling } = {}) {
    const initialState = await r2PostMediaUploadService.requestCompletion(
      organizationId,
      uploadId,
      { signal },
    );
    return r2PostMediaUploadService.pollUntilComplete(
      organizationId,
      uploadId,
      initialState,
      { signal, ...polling },
    );
  },

  async uploadToR2(
    organizationId,
    file,
    { onProgress, onUploaded, signal, polling } = {},
  ) {
    const session = await r2PostMediaUploadService.createUploadSession(
      organizationId,
      file,
      { signal },
    );
    await r2PostMediaUploadService.uploadBinary(
      session,
      file,
      { onProgress, signal },
    );
    onUploaded?.();

    try {
      const completed = await r2PostMediaUploadService.completeUpload(
        organizationId,
        session.upload_id,
        { signal, polling },
      );
      return {
        ...completed,
        upload_session_id: session.upload_id,
      };
    } catch (error) {
      const completionError = error instanceof Error
        ? error
        : new Error("Unable to verify the R2 upload.");
      // Retrying completion is idempotent and avoids uploading the same file again.
      completionError.pendingR2Finalization = {
        organizationId,
        uploadId: session.upload_id,
      };
      throw completionError;
    }
  },
};

export default r2PostMediaUploadService;
