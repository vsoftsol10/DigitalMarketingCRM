"""Logging filters for credential-bearing HTTP diagnostics."""

import logging
import re


class CredentialRedactionFilter(logging.Filter):
    """Redact credentials from low-level HTTP library log records."""

    _SECRET_ASSIGNMENT = re.compile(
        r"(?i)(\b(?:access_token|refresh_token|input_token|fb_exchange_token|"
        r"client_secret|app_secret|appsecret_proof|oauth_code|code|"
        r"id_token|signed_request)\s*[=:]\s*)[^\s&,'\";]+"
    )
    _AUTHORIZATION = re.compile(
        r"(?i)(\b(?:proxy-)?authorization\s*[:=]\s*)"
        r"(?:(?:bearer|basic)\s+)?[^\s,;'\"]+"
    )
    _BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*")
    _COOKIE = re.compile(
        r"(?i)(\b(?:cookie|set-cookie)\s*[:=]\s*)[^\r\n]+"
    )

    @classmethod
    def _redact(cls, value):
        value = cls._SECRET_ASSIGNMENT.sub(r"\1[redacted]", value)
        value = cls._AUTHORIZATION.sub(r"\1[redacted]", value)
        value = cls._BEARER.sub("Bearer [redacted]", value)
        return cls._COOKIE.sub(r"\1[redacted]", value)

    def filter(self, record):
        try:
            record.msg = self._redact(record.getMessage())
            record.args = ()
            if record.exc_info:
                formatted_exception = logging.Formatter().formatException(record.exc_info)
                record.exc_text = self._redact(formatted_exception)
                record.exc_info = None
        except Exception:
            # If rendering fails, suppress this HTTP diagnostic rather than risk
            # emitting an unredacted credential-bearing value.
            record.msg = "HTTP diagnostic suppressed by credential redaction filter"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
        return True


class GeminiDiagnosticFormatter(logging.Formatter):
    """Render only the allowlisted Gemini diagnostic fields."""

    _PROVIDER_STATUSES = frozenset({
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
    _FIELDS = (
        "request_id",
        "operation",
        "failure_category",
        "processing_stage",
        "exception_class",
        "http_status",
        "provider_status",
        "schema_field_paths",
        "schema_reasons",
        "pydantic_error_paths",
        "pydantic_error_types",
        "pydantic_error_kinds",
    )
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
        "invalid_schema", "schema_field_violation", "schema_too_complex",
        "unsupported_schema_field", "unknown",
    })
    _PYDANTIC_PATH_ROOTS = frozenset({"extracted_info"})
    _PYDANTIC_PATH_PARTS = frozenset({
        "extracted_info", "category", "sections", "heading", "items", "label",
        "value", "source", "brand", "product_or_service", "price", "features",
        "offers", "address", "contact", "dates", "event_venue", "offer_validity",
    })
    _PYDANTIC_PATH_COMPONENT = re.compile(r"\.([A-Za-z][A-Za-z0-9_]*)|\[(\d{1,4})\]")
    _PYDANTIC_ERROR_TYPES = frozenset({
        "dict_type", "extra_forbidden", "literal_error", "list_type", "missing",
        "model_attributes_type", "model_type", "string_too_long", "string_too_short",
        "string_type", "too_long", "too_short", "value_error",
    })
    _PYDANTIC_ERROR_KINDS = frozenset({
        "missing", "null", "type_mismatch", "constraint", "unknown",
    })
    _OPERATIONS = frozenset({
        "client_initialization", "files_upload", "files_get", "files_delete",
        "generate_content", "response_processing",
    })
    _FAILURE_CATEGORIES = frozenset({
        "timeout", "connection_failure", "provider_unavailable",
        "provider_http_error", "sdk_or_unexpected_error", "invalid_response",
        "invalid_patch", "hashtag_count_mismatch", "invalid_hashtags",
        "caption_length_exceeded", "invalid_extracted_info",
        "unknown_validation_failure",
    })
    _PROCESSING_STAGES = frozenset({
        "client_initialization", "temporary_image_preparation", "files_upload",
        "files_get", "files_delete", "file_state_polling", "remote_file_cleanup",
        "generate_content", "response_parsing", "response_validation",
        "patch_parsing", "patch_validation", "service_processing", "unknown",
    })
    _REQUEST_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
    _EXCEPTION_CLASS_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,79}$")

    def format(self, record):
        diagnostic_record = logging.makeLogRecord(record.__dict__.copy())
        request_id = getattr(diagnostic_record, "request_id", None)
        diagnostic_record.request_id = (
            request_id if isinstance(request_id, str) and self._REQUEST_ID_PATTERN.fullmatch(request_id)
            else "unknown"
        )
        operation = getattr(diagnostic_record, "operation", None)
        diagnostic_record.operation = (
            operation if isinstance(operation, str) and operation in self._OPERATIONS else "unknown"
        )
        failure_category = getattr(diagnostic_record, "failure_category", None)
        diagnostic_record.failure_category = (
            failure_category
            if isinstance(failure_category, str) and failure_category in self._FAILURE_CATEGORIES
            else "unknown"
        )
        processing_stage = getattr(diagnostic_record, "processing_stage", None)
        diagnostic_record.processing_stage = (
            processing_stage
            if isinstance(processing_stage, str) and processing_stage in self._PROCESSING_STAGES
            else "unknown"
        )
        exception_class = getattr(diagnostic_record, "exception_class", None)
        diagnostic_record.exception_class = (
            exception_class
            if isinstance(exception_class, str) and self._EXCEPTION_CLASS_PATTERN.fullmatch(exception_class)
            else "unknown"
        )
        provider_status = getattr(diagnostic_record, "provider_status", None)
        if not isinstance(provider_status, str) or provider_status not in self._PROVIDER_STATUSES:
            diagnostic_record.provider_status = "unknown"
        diagnostic_record.schema_field_paths = self._format_schema_paths(
            getattr(diagnostic_record, "schema_field_paths", None)
        )
        schema_reasons = getattr(diagnostic_record, "schema_reasons", None)
        if not isinstance(schema_reasons, str):
            schema_reasons = ""
        safe_reasons = [
            value for value in schema_reasons.split("|")[:3]
            if value in self._SCHEMA_REASONS and value != "unknown"
        ]
        diagnostic_record.schema_reasons = "|".join(safe_reasons) or "unknown"
        diagnostic_record.pydantic_error_paths = self._format_pydantic_paths(
            getattr(diagnostic_record, "pydantic_error_paths", None)
        )
        diagnostic_record.pydantic_error_types = self._format_allowlisted_values(
            getattr(diagnostic_record, "pydantic_error_types", None),
            self._PYDANTIC_ERROR_TYPES,
        )
        diagnostic_record.pydantic_error_kinds = self._format_allowlisted_values(
            getattr(diagnostic_record, "pydantic_error_kinds", None),
            self._PYDANTIC_ERROR_KINDS,
        )
        for field in self._FIELDS:
            if getattr(diagnostic_record, field, None) is None:
                setattr(diagnostic_record, field, "unknown")

        # Provider records must never append a message, traceback, or stack.
        diagnostic_record.msg = ""
        diagnostic_record.args = ()
        diagnostic_record.exc_info = None
        diagnostic_record.exc_text = None
        diagnostic_record.stack_info = None
        return super().format(diagnostic_record)

    @classmethod
    def _format_schema_paths(cls, value):
        if not isinstance(value, str):
            return "unknown"
        safe_paths = []
        for path in value.split("|")[:3]:
            if len(path) > 512:
                continue
            root = next((item for item in cls._SCHEMA_PATH_ROOTS if path.startswith(item)), None)
            if root is None:
                continue
            suffix = path[len(root):]
            if suffix and not (suffix.startswith(".") or suffix.startswith("[")):
                continue
            position = 0
            valid = True
            for match in cls._SCHEMA_PATH_COMPONENT.finditer(suffix):
                if match.start() != position:
                    valid = False
                    break
                component = match.group(1)
                if component is not None and component not in cls._SCHEMA_PATH_PARTS:
                    valid = False
                    break
                position = match.end()
            if valid and position == len(suffix):
                safe_paths.append(path)
        return "|".join(safe_paths) or "unknown"

    @classmethod
    def _format_pydantic_paths(cls, value):
        if not isinstance(value, str):
            return "unknown"
        safe_paths = []
        for path in value.split("|")[:3]:
            if len(path) > 256 or not any(
                path == root or path.startswith(root + ".") or path.startswith(root + "[")
                for root in cls._PYDANTIC_PATH_ROOTS
            ):
                continue
            suffix = path[len("extracted_info"):]
            position = 0
            valid = True
            for match in cls._PYDANTIC_PATH_COMPONENT.finditer(suffix):
                if match.start() != position:
                    valid = False
                    break
                component = match.group(1)
                index = match.group(2)
                if component is not None and component not in cls._PYDANTIC_PATH_PARTS:
                    valid = False
                    break
                if index is not None and int(index) > 9999:
                    valid = False
                    break
                position = match.end()
            if valid and position == len(suffix):
                safe_paths.append(path)
        return "|".join(safe_paths) or "unknown"

    @staticmethod
    def _format_allowlisted_values(value, allowed):
        if not isinstance(value, str):
            return "unknown"
        safe_values = [item for item in value.split("|")[:3] if item in allowed]
        return "|".join(safe_values) or "unknown"


class GeminiPerformanceFormatter(logging.Formatter):
    """Render only allowlisted Gemini timing fields."""

    _OPERATIONS = frozenset({
        "temporary_image_preparation",
        "files_upload",
        "file_state_poll_request",
        "file_state_polling",
        "generate_content",
        "files_delete",
        "remote_file_cleanup",
        "gemini_service_total",
        "endpoint_processing",
    })
    _CATEGORIES = frozenset({
        "success",
        "failure",
        "timeout",
        "connection_failure",
        "provider_unavailable",
        "provider_http_error",
        "sdk_or_unexpected_error",
    })
    _PROVIDER_STATUSES = GeminiDiagnosticFormatter._PROVIDER_STATUSES
    _REQUEST_ID_PATTERN = GeminiDiagnosticFormatter._REQUEST_ID_PATTERN

    def format(self, record):
        operation = getattr(record, "operation", None)
        if not isinstance(operation, str) or operation not in self._OPERATIONS:
            operation = "unknown"

        category = getattr(record, "failure_category", None)
        if not isinstance(category, str) or category not in self._CATEGORIES:
            category = "unknown"

        elapsed_ms = getattr(record, "elapsed_ms", None)
        if not isinstance(elapsed_ms, (int, float)) or isinstance(elapsed_ms, bool):
            elapsed_ms = "unknown"
        else:
            elapsed_ms = max(0, round(elapsed_ms))

        http_status = getattr(record, "http_status", None)
        if not isinstance(http_status, int) or isinstance(http_status, bool):
            http_status = "unknown"

        provider_status = getattr(record, "provider_status", None)
        if not isinstance(provider_status, str) or provider_status not in self._PROVIDER_STATUSES:
            provider_status = "unknown"
        request_id = getattr(record, "request_id", None)
        if not isinstance(request_id, str) or not self._REQUEST_ID_PATTERN.fullmatch(request_id):
            request_id = "unknown"

        return (
            f"request_id={request_id} operation={operation} elapsed_ms={elapsed_ms} "
            f"failure_category={category} http_status={http_status} "
            f"provider_status={provider_status}"
        )
