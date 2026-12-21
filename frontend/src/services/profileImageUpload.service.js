import axios from "axios";

import api from "../api/axios";

const PROFILE_IMAGE_MAX_BYTES = 5 * 1024 * 1024;
const PROFILE_IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);
const PROFILE_IMAGE_UPLOAD_TIMEOUT = 120000;

const r2Http = axios.create({
  timeout: PROFILE_IMAGE_UPLOAD_TIMEOUT,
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

function requireData(response, fallback) {
  if (!response?.data?.success) {
    throw new Error(response?.data?.message || fallback);
  }
  return response.data.data;
}

const fileHashes = new WeakMap();

async function fileHash(file) {
  if (!globalThis.crypto?.subtle || typeof file.arrayBuffer !== "function") return null;
  if (!fileHashes.has(file)) {
    fileHashes.set(file, (async () => {
      try {
        const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
        return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
      } catch {
        return null;
      }
    })());
  }
  return fileHashes.get(file);
}

async function sameFile(session, file) {
  const identity = session?.fileIdentity;
  const sameAttributes = Boolean(
    identity
    && identity.name === file.name
    && identity.size === file.size
    && identity.type === file.type
    && identity.lastModified === file.lastModified,
  );
  if (!sameAttributes) return false;
  if (session.fileReference === file) return true;
  return Boolean(identity.hash && identity.hash === await fileHash(file));
}

export function isInvalidProfileUpload(error) {
  return error?.response?.status === 400
    && error?.response?.data?.errors?.code === "profile_image_upload_invalid";
}

export function safeHttpStatus(error) {
  const status = error?.response?.status;
  return Number.isInteger(status) && status >= 100 && status <= 599 ? status : null;
}

export function profileErrorMessage(error, stage) {
  if (isInvalidProfileUpload(error)) {
    return "This image upload expired or is unavailable. Save again to upload it afresh.";
  }
  const status = safeHttpStatus(error);
  if (stage === "PROFILE_UPDATE" && (status === 401 || status === 403)) {
    return "Please sign in again to continue.";
  }
  if (status === 400) {
    return stage === "PROFILE_UPDATE"
      ? "Check your profile details and try again."
      : "The image could not be verified. Choose a valid JPEG, PNG, or WebP up to 5 MiB.";
  }
  return stage === "PROFILE_UPDATE"
    ? "Unable to save your profile. Please try again."
    : "Unable to upload or verify the profile image. Please try again.";
}

const profileImageUploadService = {
  async createUploadSession(file) {
    if (
      !file?.name
      || !PROFILE_IMAGE_TYPES.has(file.type)
      || !Number.isSafeInteger(file.size)
      || file.size < 1
      || file.size > PROFILE_IMAGE_MAX_BYTES
    ) {
      throw new Error("Choose a JPEG, PNG, or WebP image smaller than 5 MB.");
    }

    const response = await api.post("/auth/me/profile-image-upload-sessions/", {
      filename: file.name,
      content_type: file.type,
      file_size: file.size,
    });
    const session = requireData(response, "Unable to start the profile image upload.");
    let uploadUrl;
    try {
      uploadUrl = new URL(session.upload_url);
    } catch {
      throw new Error("The server returned an invalid profile image upload URL.");
    }
    if (
      !session.upload_id
      || session.method !== "PUT"
      || uploadUrl.protocol !== "https:"
      || uploadUrl.username
      || uploadUrl.password
    ) {
      throw new Error("The server returned an invalid profile image upload session.");
    }
    const contentTypeHeader = Object.keys(session.headers || {}).find(
      (name) => name.toLowerCase() === "content-type",
    );
    if (session.headers?.[contentTypeHeader] !== file.type) {
      throw new Error("The upload session does not match the selected image type.");
    }
    return {
      ...session,
      binaryUploaded: false,
      fileIdentity: {
        name: file.name,
        size: file.size,
        type: file.type,
        lastModified: file.lastModified,
        hash: await fileHash(file),
      },
      fileReference: file,
    };
  },

  async uploadBinary(session, file, { onProgress } = {}) {
    const headers = Object.fromEntries(
      Object.entries(session.headers || {}).filter(
        ([name]) => name.toLowerCase() === "content-type",
      ),
    );
    await r2Http.put(session.upload_url, file, {
      headers,
      withCredentials: false,
      timeout: PROFILE_IMAGE_UPLOAD_TIMEOUT,
      onUploadProgress: (event) => {
        const total = Number.isFinite(Number(event.total)) && Number(event.total) > 0
          ? Number(event.total)
          : file.size;
        const loaded = Math.min(total, Math.max(0, Number(event.loaded) || 0));
        onProgress?.(Math.round((loaded / total) * 100));
      },
    });
    onProgress?.(100);
  },

  async completeUpload(uploadId) {
    const response = await api.post(
      `/auth/me/profile-image-upload-sessions/${encodeURIComponent(uploadId)}/complete/`,
      {},
    );
    const data = requireData(response, "Unable to verify the profile image upload.");
    if (data?.upload_id !== uploadId || data?.status !== "COMPLETED") {
      throw new Error("The server did not verify the profile image upload.");
    }
    return data;
  },

  async uploadToR2(file, {
    pendingSession,
    onSessionChange,
    onProgress,
    onStageChange,
  } = {}) {
    const expiresAt = Date.parse(pendingSession?.expires_at);
    const expired = Number.isFinite(expiresAt) && expiresAt <= Date.now();
    let session = !expired && await sameFile(pendingSession, file)
      ? pendingSession
      : await this.createUploadSession(file);
    onSessionChange?.(session);

    if (!session.binaryUploaded) {
      onStageChange?.("UPLOADING");
      try {
        await this.uploadBinary(session, file, { onProgress });
      } catch (error) {
        // A failed or ambiguous PUT is retried with a fresh object key/session.
        onSessionChange?.(null);
        throw error;
      }
      session = { ...session, binaryUploaded: true };
      onSessionChange?.(session);
    }

    onStageChange?.("VERIFYING");
    let verified;
    try {
      verified = await this.completeUpload(session.upload_id);
    } catch (error) {
      if (error?.response?.status >= 400 && error.response.status < 500
          && error.response.status !== 409 && error.response.status !== 429) {
        onSessionChange?.(null);
      } else {
        // Completion can be retried without transferring the image again.
        onSessionChange?.(session);
      }
      throw error;
    }

    return {
      ...verified,
      upload_session: session,
    };
  },
};

export default profileImageUploadService;
