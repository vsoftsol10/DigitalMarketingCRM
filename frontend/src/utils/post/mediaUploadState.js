export function isMediaReadyForPost(media = []) {
  return media.every((item) => (
    item?.status === "UPLOADED"
    && Boolean(item.uploadSessionId || item.r2UploadSessionId)
  ));
}
