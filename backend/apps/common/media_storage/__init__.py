"""Provider-neutral object storage foundation."""

from .base import MediaStorageBackend, ObjectMetadata, ObjectReader
from .exceptions import MediaStorageConfigurationError, MediaStorageError

__all__ = [
    "MediaStorageBackend",
    "MediaStorageConfigurationError",
    "MediaStorageError",
    "ObjectMetadata",
    "ObjectReader",
]
