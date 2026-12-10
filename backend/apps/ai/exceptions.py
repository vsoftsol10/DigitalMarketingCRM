class AIIntegrationError(Exception):
    """Base exception for AI provider integration errors."""


class AICaptionGenerationError(AIIntegrationError):
    """Raised when AI caption generation fails."""


class AICaptionProviderUnavailable(AICaptionGenerationError):
    """Raised when the configured caption provider is temporarily unavailable."""


class AICaptionPayloadTooLarge(AICaptionGenerationError):
    """Raised when a validated caption request exceeds an AI payload limit."""
