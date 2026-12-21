const configuredProvider = String(
  import.meta.env?.VITE_CREATE_POST_MEDIA_PROVIDER || "R2",
).trim().toUpperCase();

// R2 is the default for new Create Post uploads. Set the Vite build variable
// to CLOUDINARY to keep the existing upload path available as a rollback.
export const CREATE_POST_MEDIA_PROVIDER = configuredProvider === "CLOUDINARY"
  ? "CLOUDINARY"
  : "R2";
