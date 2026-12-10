"""Isolated Google Gen AI SDK adapter for the Gemini Developer API."""

import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from google import genai
from google.genai import errors, types
import httpx2

from .exceptions import AICaptionGenerationError, AICaptionProviderUnavailable


logger = logging.getLogger(__name__)
performance_logger = logging.getLogger("apps.ai.gemini_performance")
_DIAGNOSTIC_REQUEST_ID = ContextVar("gemini_diagnostic_request_id", default="unknown")


@contextmanager
def diagnostic_request_context(request_id):
    """Attach one safe request identifier to all Gemini logs in this request."""
    token = _DIAGNOSTIC_REQUEST_ID.set(request_id)
    try:
        yield
    finally:
        _DIAGNOSTIC_REQUEST_ID.reset(token)


def current_diagnostic_request_id():
    return _DIAGNOSTIC_REQUEST_ID.get()


def log_safe_processing_failure(*, operation, failure_category,
                                processing_stage, exception_class,
                                pydantic_error_paths="unknown",
                                pydantic_error_types="unknown",
                                pydantic_error_kinds="unknown"):
    """Emit allowlisted response-processing diagnostics without provider data."""
    logger.error(
        "Gemini response processing failed",
        extra={
            "request_id": current_diagnostic_request_id(),
            "operation": operation,
            "failure_category": failure_category,
            "processing_stage": processing_stage,
            "exception_class": exception_class,
            "http_status": None,
            "provider_status": "unknown",
            "schema_field_paths": "unknown",
            "schema_reasons": "unknown",
            "pydantic_error_paths": pydantic_error_paths,
            "pydantic_error_types": pydantic_error_types,
            "pydantic_error_kinds": pydantic_error_kinds,
        },
    )

_SAFE_PROVIDER_STATUSES = frozenset({
    "OK",
    "CANCELLED",
    "UNKNOWN",
    "INVALID_ARGUMENT",
    "DEADLINE_EXCEEDED",
    "NOT_FOUND",
    "ALREADY_EXISTS",
    "PERMISSION_DENIED",
    "RESOURCE_EXHAUSTED",
    "FAILED_PRECONDITION",
    "ABORTED",
    "OUT_OF_RANGE",
    "UNAUTHENTICATED",
    "UNAVAILABLE",
    "DATA_LOSS",
    "INTERNAL",
})

_SCHEMA_PATH_ROOTS = (
    "generation_config.response_schema",
    "generation_config.response_json_schema",
    "generation_config.responseSchema",
    "generation_config.responseJsonSchema",
    "generationConfig.responseSchema",
    "generationConfig.responseJsonSchema",
    "generate_content_request.generation_config.response_schema",
    "generate_content_request.generation_config.response_json_schema",
    "GenerateContentRequest.generation_config.response_schema",
    "GenerateContentRequest.generationConfig.responseJsonSchema",
    "generateContentRequest.generationConfig.responseSchema",
    "generateContentRequest.generationConfig.responseJsonSchema",
)
_SCHEMA_PATH_PARTS = frozenset({
    "additionalProperties", "address", "allOf", "anyOf", "brand", "caption",
    "category", "contact", "dates", "default", "description", "enum",
    "event_venue", "extracted_info", "features", "hashtags", "heading",
    "items", "label", "maxItems", "maxLength", "minItems", "minLength",
    "nullable", "offers", "offer_validity", "price", "product_or_service",
    "properties", "propertyOrdering", "required", "sections", "source", "target_fields",
    "title", "type", "value", "warnings", "caption_replacements", "old_text",
    "new_text", "clarification_required", "clarification_question",
})
_SCHEMA_PATH_COMPONENT = re.compile(r"\.([A-Za-z][A-Za-z0-9_]*)|\[(\d+)\]")
_SCHEMA_REASONS = frozenset({
    "invalid_schema",
    "schema_field_violation",
    "schema_too_complex",
    "unsupported_schema_field",
    "unknown",
})
_PROVIDER_SCHEMA_REASON_CODES = {
    "INVALID_ARGUMENT": "invalid_schema",
    "INVALID_SCHEMA": "invalid_schema",
    "SCHEMA_FIELD_VIOLATION": "schema_field_violation",
    "SCHEMA_TOO_COMPLEX": "schema_too_complex",
    "SCHEMA_COMPLEXITY_EXCEEDED": "schema_too_complex",
    "UNSUPPORTED_SCHEMA_FIELD": "unsupported_schema_field",
}


def _log_performance(*, operation, elapsed_ms, failure_category,
                     http_status=None, provider_status="unknown"):
    """Emit only the fields accepted by GeminiPerformanceFormatter."""
    performance_logger.info(
        "Gemini performance measurement",
        extra={
            "request_id": current_diagnostic_request_id(),
            "operation": operation,
            "elapsed_ms": elapsed_ms,
            "failure_category": failure_category,
            "http_status": http_status,
            "provider_status": provider_status,
        },
    )


class GeminiClient:
    """Small, timeout-bounded adapter around the official Google SDK."""

    def __init__(self, *, api_key=None):
        configured_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        if not configured_key:
            raise AICaptionGenerationError(
                "Gemini caption generation is not configured."
            )

        timeout_ms = settings.AI_CAPTION_GEMINI_TIMEOUT_SECONDS * 1000
        try:
            self._client = genai.Client(
                api_key=configured_key,
                http_options=types.HttpOptions(
                    timeout=timeout_ms,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        except Exception as exc:
            self._raise_safe_error("client_initialization", exc)

    @staticmethod
    def _status_code(exc):
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(exc, "code", None)
        return status if isinstance(status, int) else None

    @staticmethod
    def _safe_provider_status(exc):
        if not isinstance(exc, errors.APIError):
            return "unknown"
        provider_status = getattr(exc, "status", None)
        if isinstance(provider_status, str) and provider_status in _SAFE_PROVIDER_STATUSES:
            return provider_status
        return "unknown"

    @staticmethod
    def _safe_schema_field_path(value):
        if not isinstance(value, str) or len(value) > 512:
            return None

        root = next((item for item in _SCHEMA_PATH_ROOTS if value.startswith(item)), None)
        if root is None:
            return None
        suffix = value[len(root):]
        if suffix and not (suffix.startswith(".") or suffix.startswith("[")):
            return None

        position = 0
        for match in _SCHEMA_PATH_COMPONENT.finditer(suffix):
            if match.start() != position:
                return None
            component = match.group(1)
            if component is not None and component not in _SCHEMA_PATH_PARTS:
                return None
            position = match.end()
        if position != len(suffix):
            return None
        return value

    @classmethod
    def _schema_error_diagnostics(cls, exc):
        """Return allowlisted schema paths/reasons, never provider prose."""
        details = getattr(exc, "details", None)
        if isinstance(details, dict):
            details = details.get("error", details).get("details", [])
        if not isinstance(details, list):
            return "unknown", "unknown"

        field_paths = []
        reasons = []
        descriptions = []
        reason_codes = []
        for detail in details:
            if not isinstance(detail, dict):
                continue
            detail_type = detail.get("@type", "")
            if detail_type.endswith("google.rpc.BadRequest"):
                violations = detail.get("fieldViolations", [])
                if isinstance(violations, list):
                    for violation in violations:
                        if not isinstance(violation, dict):
                            continue
                        safe_path = cls._safe_schema_field_path(violation.get("field"))
                        if safe_path:
                            field_paths.append(safe_path)
                            description = violation.get("description")
                            if isinstance(description, str):
                                descriptions.append(description.casefold())
            elif detail_type.endswith("google.rpc.ErrorInfo"):
                reason = detail.get("reason")
                if isinstance(reason, str):
                    reason_codes.append(reason)

        field_paths = list(dict.fromkeys(field_paths))[:3]
        for raw_reason in reason_codes:
            mapped_reason = _PROVIDER_SCHEMA_REASON_CODES.get(raw_reason)
            if mapped_reason and mapped_reason != "invalid_schema":
                reasons.append(mapped_reason)

        for description in descriptions:
            if any(term in description for term in (
                "too complex", "complexity", "nesting depth", "state limit", "too many states"
            )):
                reasons.append("schema_too_complex")
            elif any(term in description for term in (
                "unsupported", "unknown field", "unrecognized field", "cannot find field", "no field named"
            )):
                reasons.append("unsupported_schema_field")
            elif any(term in description for term in ("invalid", "must be", "expected")):
                reasons.append("invalid_schema")
            else:
                reasons.append("schema_field_violation")

        safe_reasons = [reason for reason in dict.fromkeys(reasons) if reason in _SCHEMA_REASONS][:3]
        return "|".join(field_paths) or "unknown", "|".join(safe_reasons) or "unknown"

    @classmethod
    def _error_details(cls, exc):
        status = cls._status_code(exc)
        provider_status = cls._safe_provider_status(exc)
        error_class = AICaptionGenerationError
        if isinstance(exc, (httpx2.TimeoutException, TimeoutError)):
            category = "timeout"
            message = "Gemini caption generation timed out. Please try again."
        elif isinstance(exc, (httpx2.ConnectError, ConnectionError)):
            category = "connection_failure"
            message = "Unable to reach the Gemini service. Please try again."
        elif isinstance(exc, errors.APIError) and status == 503:
            category = "provider_unavailable"
            message = "The AI caption service is temporarily unavailable. Please try again shortly."
            error_class = AICaptionProviderUnavailable
        elif isinstance(exc, errors.APIError):
            category = "provider_http_error"
            message = "The Gemini service could not generate a caption. Please try again."
        else:
            category = "sdk_or_unexpected_error"
            message = "Unable to generate an AI caption right now. Please try again."

        return status, provider_status, error_class, category, message

    @classmethod
    def _raise_safe_error(cls, operation, exc):
        status, provider_status, error_class, category, message = cls._error_details(exc)
        schema_field_paths, schema_reasons = cls._schema_error_diagnostics(exc)

        # Provider messages and request objects can contain user content or file
        # identifiers. Log only allowlisted status metadata and safe classifications.
        logger.error(
            "Gemini provider operation failed",
            extra={
                "request_id": current_diagnostic_request_id(),
                "provider": "gemini",
                "operation": operation,
                "failure_category": category,
                "processing_stage": operation,
                "exception_class": type(exc).__name__,
                "http_status": status,
                "provider_status": provider_status,
                "schema_field_paths": schema_field_paths,
                "schema_reasons": schema_reasons,
            },
        )
        raise error_class(message) from exc

    def _call(self, operation, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            result = function(*args, **kwargs)
        except Exception as exc:
            status, provider_status, _, category, _ = self._error_details(exc)
            _log_performance(
                operation=(
                    "file_state_poll_request"
                    if operation == "files_get"
                    else operation
                ),
                elapsed_ms=(time.perf_counter() - started) * 1000,
                failure_category=category,
                http_status=status,
                provider_status=provider_status,
            )
            self._raise_safe_error(operation, exc)
        else:
            _log_performance(
                operation=(
                    "file_state_poll_request"
                    if operation == "files_get"
                    else operation
                ),
                elapsed_ms=(time.perf_counter() - started) * 1000,
                failure_category="success",
            )
            return result

    def upload_file(self, *, file, mime_type):
        return self._call(
            "files_upload",
            self._client.files.upload,
            file=file,
            config=types.UploadFileConfig(mime_type=mime_type),
        )

    def get_file(self, *, name):
        return self._call("files_get", self._client.files.get, name=name)

    def generate_content(self, *, model, contents, config):
        return self._call(
            "generate_content",
            self._client.models.generate_content,
            model=model,
            contents=contents,
            config=config,
        )

    def delete_file(self, *, name):
        return self._call("files_delete", self._client.files.delete, name=name)

    def close(self):
        self._client.close()
