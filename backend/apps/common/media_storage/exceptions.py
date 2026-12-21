class MediaStorageConfigurationError(RuntimeError):
    """Raised when an object storage provider is missing valid settings."""


class MediaStorageError(RuntimeError):
    """Raised when an object storage operation fails."""
