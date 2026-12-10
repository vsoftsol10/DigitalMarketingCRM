import json
import logging
import re

from django.conf import settings
from groq import APIConnectionError, APIStatusError, APITimeoutError, Groq

from .exceptions import AICaptionGenerationError, AICaptionPayloadTooLarge


_JSON_STRING_ESCAPE = re.compile(r'["\\\x00-\x1f]')
_SAFE_DIAGNOSTIC_VALUE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
logger = logging.getLogger(__name__)


def _safe_diagnostic_value(value):
    """Keep structured identifiers bounded and free from control characters."""
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        candidate = str(value)
        if _SAFE_DIAGNOSTIC_VALUE.fullmatch(candidate):
            return candidate
    return None


def _groq_error_metadata(exc):
    status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int) or isinstance(status_code, bool):
        status_code = None

    body = getattr(exc, "body", None)
    error_body = body.get("error", body) if isinstance(body, dict) else None
    if not isinstance(error_body, dict):
        error_body = {}

    error_code = _safe_diagnostic_value(error_body.get("code"))
    error_type = _safe_diagnostic_value(error_body.get("type"))

    request_id = _safe_diagnostic_value(getattr(exc, "request_id", None))
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if request_id is None and headers is not None:
        for header_name in (
            "x-request-id",
            "request-id",
            "x-groq-request-id",
            "groq-request-id",
        ):
            request_id = _safe_diagnostic_value(headers.get(header_name))
            if request_id is not None:
                break

    return status_code, error_code, error_type, request_id


def _groq_failure_category(exc):
    if isinstance(exc, APITimeoutError):
        return "timeout", "Groq request timed out."
    if isinstance(exc, APIStatusError):
        return "provider_http_error", "Groq provider returned an HTTP error."
    if isinstance(exc, APIConnectionError):
        return "connection_failure", "Groq connection failed."
    if isinstance(exc, (TypeError, ValueError, UnicodeError)):
        return "sdk_serialization_failure", "Groq SDK request serialization failed."
    return "unexpected_sdk_failure", "Unexpected error during Groq request."


def _log_groq_failure(exc):
    category, safe_message = _groq_failure_category(exc)
    status_code, error_code, error_type, request_id = _groq_error_metadata(exc)
    if category == "provider_http_error" and status_code is not None:
        safe_message = f"Groq provider returned HTTP {status_code}."

    diagnostic = {
        "event": "groq_vision_request_failed",
        "exception_class": type(exc).__name__[:80],
        "http_status": status_code,
        "groq_error_code": error_code,
        "groq_error_type": error_type,
        "groq_request_id": request_id,
        "failure_category": category,
        "message": safe_message[:160],
    }
    # Do not attach exc_info or serialize the exception, SDK response body, or
    # request payload. Only the allowlisted metadata above reaches the log.
    logger.error(
        "groq_vision_sdk_failure %s",
        json.dumps(diagnostic, separators=(",", ":")),
    )


def _compact_json_utf8_size(value):
    """Count compact JSON UTF-8 bytes without materializing large strings."""
    if isinstance(value, str):
        if value.isascii() and not _JSON_STRING_ESCAPE.search(value):
            # Base64 data URLs take this path: ASCII character count equals
            # UTF-8 byte count, with no escaping or copy required.
            return len(value) + 2
        if not _JSON_STRING_ESCAPE.search(value):
            return len(value.encode("utf-8")) + 2
        return len(
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )
    if value is None:
        return 4
    if value is True:
        return 4
    if value is False:
        return 5
    if isinstance(value, (int, float)):
        return len(
            json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        )
    if isinstance(value, (list, tuple)):
        if not value:
            return 2
        return 2 + len(value) - 1 + sum(
            _compact_json_utf8_size(item) for item in value
        )
    if isinstance(value, dict):
        if not value:
            return 2
        return 2 + len(value) - 1 + sum(
            _compact_json_utf8_size(key)
            + 1
            + _compact_json_utf8_size(item)
            for key, item in value.items()
        )
    raise TypeError(f"Unsupported Groq JSON request value: {type(value).__name__}")


def _serialized_request_body_size_bytes(payload):
    """Count UTF-8 bytes using Groq 1.7.0's compact JSON encoding settings.

    This mirrors the SDK's ``ensure_ascii=False``, compact separators, and
    ``allow_nan=False`` encoding without constructing a second full body or a
    full JSON-escaped copy of the Base64 image string. The SDK may change its
    transformations in a future version; this is a preflight calculation,
    not an interception of bytes at the HTTP transport.
    """
    return _compact_json_utf8_size(payload)


class GroqVisionClient:
    """Groq client isolated from the existing text-only caption client."""

    def __init__(self):
        if not settings.GROQ_API_KEY:
            raise AICaptionGenerationError(
                "AI caption generation is not configured."
            )
        if not settings.GROQ_VISION_MODEL:
            raise AICaptionGenerationError(
                "AI vision caption generation is not configured."
            )

        self.client = Groq(
            api_key=settings.GROQ_API_KEY,
            timeout=settings.AI_CAPTION_GROQ_TIMEOUT_SECONDS,
            max_retries=0,
        )

    def generate_structured_response(self, *, messages):
        request_payload = {
            "model": settings.GROQ_VISION_MODEL,
            "messages": messages,
            "temperature": 0.4,
            "max_completion_tokens": settings.AI_CAPTION_MAX_COMPLETION_TOKENS,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        if (
            _serialized_request_body_size_bytes(request_payload)
            > settings.AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES
        ):
            raise AICaptionPayloadTooLarge(
                "The conversation and image are too large to send to the AI "
                "service. Please shorten the conversation or use a smaller image."
            )

        try:
            response = self.client.chat.completions.create(**request_payload)
        except APITimeoutError as exc:
            _log_groq_failure(exc)
            raise AICaptionGenerationError(
                "Caption generation timed out. Please try again."
            ) from exc
        except Exception as exc:
            _log_groq_failure(exc)
            raise AICaptionGenerationError(
                "Unable to generate an AI caption right now. Please try again."
            ) from exc

        choices = getattr(response, "choices", None) or []
        if not choices:
            raise AICaptionGenerationError(
                "The AI did not return a caption. Please try again."
            )

        content = getattr(getattr(choices[0], "message", None), "content", None)
        if not isinstance(content, str) or not content.strip():
            raise AICaptionGenerationError(
                "The AI returned an empty caption. Please try again."
            )
        return content.strip()
