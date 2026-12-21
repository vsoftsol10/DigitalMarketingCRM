from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO


@dataclass(frozen=True)
class ObjectMetadata:
    key: str
    size: int
    content_type: str | None = None
    etag: str | None = None
    last_modified: datetime | None = None
    cache_control: str | None = None
    custom_metadata: dict[str, str] | None = None


@dataclass
class ObjectReader:
    stream: BinaryIO
    size: int
    content_type: str | None = None

    def close(self):
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class MediaStorageBackend(ABC):
    """Common object operations implemented by each storage provider."""

    @abstractmethod
    def upload_file(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        cache_control: str | None = None,
    ) -> str:
        """Upload a file-like object and return its provider-neutral key."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Return whether an object exists."""

    @abstractmethod
    def get_metadata(self, key: str) -> ObjectMetadata:
        """Return the object's stored metadata."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Delete an object."""

    @abstractmethod
    def public_url(self, key: str) -> str:
        """Return a stable public URL for an object."""

    @abstractmethod
    def open_file(self, key: str) -> ObjectReader:
        """Open an object for streaming reads."""
