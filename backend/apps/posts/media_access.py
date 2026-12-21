from apps.common.media_storage.r2 import R2MediaStorage

from .models import PostMediaStorageProvider


class PostMediaAccess:
    """Resolve a post media object's public URL and binary stream by provider."""

    def __init__(self, media):
        self.media = media
        self._r2_reader = None

    @property
    def url(self):
        if self.provider == PostMediaStorageProvider.R2:
            object_key = self.media.r2_object_key
            if not object_key:
                return ""
            return R2MediaStorage().public_url(object_key)
        if not self.media.file:
            return ""
        return self.media.file.url

    @property
    def size(self):
        file_size = getattr(self.media, "file_size", None)
        if file_size is not None:
            return file_size
        if self.provider == PostMediaStorageProvider.R2:
            return self.media.r2_upload_session.actual_size if self.media.r2_upload_session else None
        return self.media.file.size if self.media.file else None

    def open(self, mode="rb"):
        if mode not in {"r", "rb"}:
            raise ValueError("Post media access supports read-only open modes.")
        if self.provider == PostMediaStorageProvider.R2:
            object_key = self.media.r2_object_key
            if not object_key:
                raise ValueError("R2 post media has no upload session reference.")
            self._r2_reader = R2MediaStorage().open_file(object_key)
            return self._r2_reader.stream
        if not self.media.file:
            raise ValueError("Post media file is missing.")
        self.media.file.open(mode)
        return getattr(self.media.file, "file", self.media.file)

    def close(self):
        if self._r2_reader is not None:
            self._r2_reader.close()
            self._r2_reader = None
        elif self.media.file:
            self.media.file.close()

    @property
    def provider(self):
        # Treat older file-like objects as Cloudinary references, matching the
        # PostMedia field's historical provider and preserving its URL/open API.
        return getattr(
            self.media,
            "storage_provider",
            PostMediaStorageProvider.CLOUDINARY,
        )
