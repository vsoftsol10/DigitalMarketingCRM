import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx2
from django.conf import settings
from django.test import SimpleTestCase, override_settings
from google.genai import _transformers, errors, types
from pydantic import ValidationError

from config.log_filters import GeminiDiagnosticFormatter, GeminiPerformanceFormatter
from apps.ai.exceptions import AICaptionGenerationError, AICaptionProviderUnavailable
from apps.ai.gemini_client import GeminiClient, diagnostic_request_context
from apps.ai.gemini_service import (
    GEMINI_PATCH_SYSTEM_INSTRUCTIONS,
    GEMINI_SYSTEM_INSTRUCTIONS,
    GEMINI_TEXT_SYSTEM_INSTRUCTIONS,
    GEMINI_PATCH_SYSTEM_INSTRUCTIONS,
    GeminiCaptionSchema,
    GeminiCaptionPatchSchema,
    GeminiCaptionService,
    GeminiExtractedInfoPatchSchema,
    GeminiExtractedInfoSchema,
    GeminiInformationSection,
)


def valid_gemini_json(hashtag_count=2):
    return json.dumps({
        "caption": "A clear caption from the poster.",
        "hashtags": [f"#tag{index}" for index in range(1, hashtag_count + 1)],
        "extracted_info": {
            "category": "product_advertisement",
            "sections": [{
                "heading": "Product Details",
                "items": [{
                    "label": "Product",
                    "value": "A visible product",
                    "source": "poster",
                }],
            }],
            "brand": None,
            "product_or_service": "A visible product",
            "price": None,
            "features": [],
            "offers": [],
            "address": None,
            "contact": None,
        },
        "warnings": [],
    })


def valid_prompt_only_gemini_json(hashtag_count=2):
    response = json.loads(valid_gemini_json(hashtag_count))
    response["extracted_info"]["sections"][0]["items"][0]["source"] = "prompt"
    response["extracted_info"]["product_or_service"] = None
    return json.dumps(response)


def valid_patch_json(**overrides):
    payload = {
        "target_fields": [],
        "clarification_required": False,
    }
    payload.update(overrides)
    return json.dumps(payload)


class FakeGeminiClient:
    def __init__(self, *, upload_state="ACTIVE", upload_states=None,
                 poll_states=None, response=None):
        self.upload_state = upload_state
        self.upload_states = list(upload_states or [])
        self.poll_states = list(poll_states or [])
        self.response = response or SimpleNamespace(text=valid_gemini_json())
        self.uploaded_file = None
        self.uploaded_files = []
        self.uploaded_file_payloads = []
        self.uploaded_file_is_io_base = False
        self.uploaded_file_was_open_during_upload = False
        self.deleted_names = []
        self.get_names = []
        self.generate_kwargs = None
        self.generate_kwargs_history = []
        self.deleted_names_at_generation = []
        self.generate_content_call_count = 0
        self.upload_error = None
        self.upload_error_on_call = None
        self.generate_error = None
        self.generate_errors = []
        self.delete_error = None
        self.delete_error_names = set()
        self.close = Mock()

    def upload_file(self, *, file, mime_type):
        upload_index = len(self.uploaded_files)
        self.uploaded_file = file
        self.uploaded_files.append(file)
        self.uploaded_file_is_io_base = isinstance(file, io.IOBase)
        self.uploaded_file_was_open_during_upload = not file.closed
        file.seek(0)
        self.uploaded_file_payloads.append(file.read())
        file.seek(0)
        if self.upload_error or self.upload_error_on_call == upload_index + 1:
            raise self.upload_error or RuntimeError("mock upload failure")
        name = "files/test-image" if upload_index == 0 else f"files/test-image-{upload_index + 1}"
        state = (
            self.upload_states[upload_index]
            if upload_index < len(self.upload_states)
            else self.upload_state
        )
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type=mime_type,
            state=state,
        )

    def get_file(self, *, name):
        self.get_names.append(name)
        state = self.poll_states.pop(0) if self.poll_states else "PROCESSING"
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type="image/jpeg",
            state=state,
        )

    def generate_content(self, **kwargs):
        self.generate_content_call_count += 1
        self.generate_kwargs = kwargs
        self.generate_kwargs_history.append(kwargs)
        self.deleted_names_at_generation.append(list(self.deleted_names))
        if self.generate_errors:
            error = self.generate_errors.pop(0)
            if error:
                raise error
        if self.generate_error:
            raise self.generate_error
        return self.response

    def delete_file(self, *, name):
        self.deleted_names.append(name)
        if self.delete_error or name in self.delete_error_names:
            raise self.delete_error or RuntimeError("mock delete failure")


@override_settings(
    GEMINI_API_KEY="test-key-not-a-real-secret",
GEMINI_MODEL="gemini-3.5-flash-lite",
    AI_CAPTION_GEMINI_TIMEOUT_SECONDS=23,
)
class GeminiClientTests(SimpleTestCase):
    @staticmethod
    def _capture_configured_diagnostic(extra=None):
        logger = logging.getLogger("apps.ai.gemini_client")
        handler = next(
            handler
            for handler in logger.handlers
            if isinstance(handler, logging.StreamHandler)
        )
        original_stream = handler.stream
        captured = io.StringIO()
        handler.setStream(captured)
        try:
            logger.error("message text must not appear", extra=extra or {})
        finally:
            handler.setStream(original_stream)
        return captured.getvalue()

    def test_configured_console_displays_only_safe_gemini_diagnostic_fields(self):
        output = self._capture_configured_diagnostic({
            "operation": "generate_content",
            "failure_category": "provider_http_error",
            "exception_class": "APIError",
            "http_status": 429,
            "provider_status": "INVALID_ARGUMENT",
        })

        self.assertEqual(
            output,
            "request_id=unknown operation=generate_content "
            "failure_category=provider_http_error "
            "processing_stage=unknown "
            "exception_class=APIError http_status=429 "
            "provider_status=INVALID_ARGUMENT "
            "schema_field_paths=unknown schema_reasons=unknown "
            "pydantic_error_paths=unknown pydantic_error_types=unknown "
            "pydantic_error_kinds=unknown\n",
        )
        self.assertNotIn("message text must not appear", output)

    def test_configured_console_displays_safe_correlated_validation_diagnostics(self):
        output = self._capture_configured_diagnostic({
            "request_id": "a" * 32,
            "operation": "response_processing",
            "failure_category": "hashtag_count_mismatch",
            "processing_stage": "response_validation",
            "exception_class": "AICaptionGenerationError",
            "http_status": None,
            "provider_status": "unknown",
            "raw_response": "private caption and contact details",
        })

        self.assertEqual(
            output,
            f"request_id={'a' * 32} operation=response_processing "
            "failure_category=hashtag_count_mismatch "
            "processing_stage=response_validation "
            "exception_class=AICaptionGenerationError http_status=unknown "
            "provider_status=unknown schema_field_paths=unknown "
            "schema_reasons=unknown pydantic_error_paths=unknown "
            "pydantic_error_types=unknown pydantic_error_kinds=unknown\n",
        )
        self.assertNotIn("private caption", output)

    def test_configured_console_sanitizes_invalid_diagnostic_fields(self):
        output = self._capture_configured_diagnostic({
            "request_id": "not-a-request-id",
            "operation": "sensitive user prompt",
            "failure_category": "private provider response",
            "processing_stage": "image://private-uri",
        })

        self.assertIn("request_id=unknown", output)
        self.assertIn("operation=unknown", output)
        self.assertIn("failure_category=unknown", output)
        self.assertIn("processing_stage=unknown", output)
        self.assertNotIn("private", output)

    def test_configured_console_formats_records_with_missing_optional_fields(self):
        output = self._capture_configured_diagnostic({"operation": "files_upload"})

        self.assertEqual(
            output,
            "request_id=unknown operation=files_upload failure_category=unknown "
            "processing_stage=unknown "
            "exception_class=unknown http_status=unknown "
            "provider_status=unknown schema_field_paths=unknown "
            "schema_reasons=unknown pydantic_error_paths=unknown "
            "pydantic_error_types=unknown pydantic_error_kinds=unknown\n",
        )

    def test_configured_console_replaces_unrecognized_provider_status(self):
        output = self._capture_configured_diagnostic({
            "operation": "generate_content",
            "provider_status": "INVALID_ARGUMENT private details",
        })

        self.assertIn("provider_status=unknown", output)
        self.assertNotIn("private details", output)

    def test_configured_console_renders_only_safe_schema_diagnostics(self):
        output = self._capture_configured_diagnostic({
            "operation": "generate_content",
            "failure_category": "provider_http_error",
            "exception_class": "ClientError",
            "http_status": 400,
            "provider_status": "INVALID_ARGUMENT",
            "schema_field_paths": (
                "generation_config.response_schema.properties.sections.maxItems"
            ),
            "schema_reasons": "schema_too_complex|PRIVATE_PROVIDER_REASON",
            "raw_message": "never render this",
        })

        self.assertIn(
            "schema_field_paths=generation_config.response_schema.properties.sections.maxItems",
            output,
        )
        self.assertIn("schema_reasons=schema_too_complex", output)
        self.assertNotIn("PRIVATE_PROVIDER_REASON", output)
        self.assertNotIn("never render this", output)

    def test_performance_formatter_only_renders_safe_allowlisted_fields(self):
        record = logging.LogRecord(
            "apps.ai.gemini_performance",
            logging.INFO,
            __file__,
            1,
            "sensitive prompt, image bytes, URI, and API key",
            (),
            None,
        )
        record.operation = "generate_content"
        record.elapsed_ms = 12.6
        record.failure_category = "success"
        record.http_status = None
        record.provider_status = "unknown"
        record.gemini_file_uri = "sensitive-file-uri"

        output = GeminiPerformanceFormatter().format(record)

        self.assertEqual(
            output,
            "request_id=unknown operation=generate_content elapsed_ms=13 "
            "failure_category=success http_status=unknown "
            "provider_status=unknown",
        )
        for sensitive_value in (
            "sensitive prompt",
            "image bytes",
            "sensitive-file-uri",
            "API key",
        ):
            self.assertNotIn(sensitive_value, output)

    def test_client_records_successful_sdk_operation_duration(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()

        with patch("apps.ai.gemini_client.performance_logger.info") as log_info:
            result = client._call("generate_content", Mock(return_value="ok"))

        self.assertEqual(result, "ok")
        extra = log_info.call_args.kwargs["extra"]
        self.assertEqual(extra["operation"], "generate_content")
        self.assertEqual(extra["failure_category"], "success")
        self.assertGreaterEqual(extra["elapsed_ms"], 0)
        self.assertIsNone(extra["http_status"])
        self.assertEqual(extra["provider_status"], "unknown")
        client.close()

    def test_file_poll_request_records_each_sdk_call_duration(self):
        with patch("apps.ai.gemini_client.genai.Client") as sdk_client:
            client = GeminiClient()
        sdk_client.return_value.files.get.return_value = SimpleNamespace(state="ACTIVE")

        with patch("apps.ai.gemini_client.performance_logger.info") as log_info:
            client.get_file(name="sensitive-file-name")

        extra = log_info.call_args.kwargs["extra"]
        self.assertEqual(extra["operation"], "file_state_poll_request")
        self.assertEqual(extra["failure_category"], "success")
        self.assertGreaterEqual(extra["elapsed_ms"], 0)
        self.assertNotIn("sensitive-file-name", repr(log_info.call_args))
        client.close()

    def test_failed_sdk_generation_records_duration_and_safe_provider_status(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.ServerError(
            504,
            {"error": {"status": "DEADLINE_EXCEEDED", "message": "private prompt"}},
        )

        with (
            patch("apps.ai.gemini_client.performance_logger.info") as log_info,
            patch("apps.ai.gemini_client.logger.error"),
        ):
            with self.assertRaises(AICaptionGenerationError):
                client._call("generate_content", Mock(side_effect=provider_error))

        extra = log_info.call_args.kwargs["extra"]
        self.assertEqual(extra["operation"], "generate_content")
        self.assertEqual(extra["failure_category"], "provider_http_error")
        self.assertGreaterEqual(extra["elapsed_ms"], 0)
        self.assertEqual(extra["http_status"], 504)
        self.assertEqual(extra["provider_status"], "DEADLINE_EXCEEDED")
        self.assertNotIn("private prompt", repr(log_info.call_args))
        client.close()

    def test_initializes_sdk_with_explicit_key_and_bounded_timeout(self):
        with patch("apps.ai.gemini_client.genai.Client") as sdk_client:
            client = GeminiClient()

        sdk_client.assert_called_once()
        kwargs = sdk_client.call_args.kwargs
        self.assertEqual(kwargs["api_key"], "test-key-not-a-real-secret")
        self.assertEqual(kwargs["http_options"].timeout, 23_000)
        self.assertEqual(kwargs["http_options"].retry_options.attempts, 1)
        client.close()

    @override_settings(GEMINI_API_KEY="")
    @patch("apps.ai.gemini_client.genai.Client")
    def test_missing_api_key_fails_before_sdk_initialization(self, sdk_client):
        with self.assertRaisesRegex(AICaptionGenerationError, "not configured"):
            GeminiClient()
        sdk_client.assert_not_called()

    def test_timeout_errors_are_mapped_to_safe_generation_error(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaisesRegex(AICaptionGenerationError, "timed out"):
                client._call(
                    "generate_content",
                    Mock(side_effect=httpx2.ReadTimeout("sensitive provider text")),
                )

        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["failure_category"], "timeout")
        self.assertNotIn("sensitive provider text", repr(log_error.call_args))
        client.close()

    def test_files_and_generation_methods_use_sdk_37_arguments(self):
        with patch("apps.ai.gemini_client.genai.Client") as sdk_factory:
            client = GeminiClient()
        sdk = sdk_factory.return_value
        stream = io.BytesIO(b"image")
        config = types.GenerateContentConfig(response_mime_type="application/json")

        with patch("apps.ai.gemini_client.performance_logger.info") as log_info:
            client.upload_file(file=stream, mime_type="image/jpeg")
            client.get_file(name="files/example")
            client.generate_content(
                model="gemini-3.5-flash-lite",
                contents="prompt",
                config=config,
            )
            client.delete_file(name="files/example")

        upload_call = sdk.files.upload.call_args
        self.assertIs(upload_call.kwargs["file"], stream)
        self.assertIsInstance(upload_call.kwargs["config"], types.UploadFileConfig)
        self.assertEqual(upload_call.kwargs["config"].mime_type, "image/jpeg")
        sdk.files.get.assert_called_once_with(name="files/example")
        sdk.models.generate_content.assert_called_once_with(
            model="gemini-3.5-flash-lite",
            contents="prompt",
            config=config,
        )
        sdk.files.delete.assert_called_once_with(name="files/example")
        self.assertEqual(
            [call.kwargs["extra"]["operation"] for call in log_info.call_args_list],
            [
                "files_upload",
                "file_state_poll_request",
                "generate_content",
                "files_delete",
            ],
        )
        client.close()

    def test_provider_http_error_status_is_logged_without_provider_message(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.ClientError(
            code=413,
            response_json={
                "error": {
                    "status": "INVALID_ARGUMENT",
                    "message": "sensitive provider body",
                    "details": [{"reason": "private provider detail"}],
                }
            },
        )

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaisesRegex(AICaptionGenerationError, "Gemini service"):
                client._call("files_upload", Mock(side_effect=provider_error))

        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["failure_category"], "provider_http_error")
        self.assertEqual(extra["http_status"], 413)
        self.assertEqual(extra["provider_status"], "INVALID_ARGUMENT")
        self.assertEqual(extra["exception_class"], "ClientError")
        self.assertEqual(extra["schema_field_paths"], "unknown")
        self.assertEqual(extra["schema_reasons"], "unknown")
        self.assertNotIn("sensitive provider body", repr(log_error.call_args))
        self.assertNotIn("private provider detail", repr(log_error.call_args))
        client.close()

    def test_schema_field_violations_log_only_allowlisted_paths_and_reason_categories(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.ClientError(
            code=400,
            response_json={
                "error": {
                    "status": "INVALID_ARGUMENT",
                    "message": "raw provider message with private prompt",
                    "details": [{
                        "@type": "type.googleapis.com/google.rpc.BadRequest",
                        "fieldViolations": [{
                            "field": (
                                "generation_config.response_schema.properties"
                                ".extracted_info.properties.sections.maxItems"
                            ),
                            "description": (
                                "Schema has too many states; private prompt; "
                                "https://generativelanguage.googleapis.com/v1beta/files/private-file-id; "
                                "DUMMY_API_KEY; YWJjZGVmZ2hpamtsbW5vcA=="
                            ),
                        }],
                    }, {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "SCHEMA_TOO_COMPLEX",
                    }],
                }
            },
        )

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaises(AICaptionGenerationError):
                client._call("generate_content", Mock(side_effect=provider_error))

        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["http_status"], 400)
        self.assertEqual(extra["provider_status"], "INVALID_ARGUMENT")
        self.assertEqual(
            extra["schema_field_paths"],
            "generation_config.response_schema.properties.extracted_info.properties.sections.maxItems",
        )
        self.assertEqual(extra["schema_reasons"], "schema_too_complex")
        rendered = repr(log_error.call_args)
        for sensitive_value in (
            "raw provider message",
            "private prompt",
            "private-file-id",
            "DUMMY_API_KEY",
            "YWJjZGVmZ2hpamtsbW5vcA==",
        ):
            self.assertNotIn(sensitive_value, rendered)
        client.close()

    def test_unrecognized_schema_paths_and_reasons_are_not_logged(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.ClientError(
            code=400,
            response_json={
                "error": {
                    "status": "INVALID_ARGUMENT",
                    "message": "do not log this",
                    "details": [{
                        "@type": "type.googleapis.com/google.rpc.BadRequest",
                        "fieldViolations": [{
                            "field": "generation_config.response_schema.secret_token",
                            "description": "do not log this detail",
                        }],
                    }, {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "PRIVATE_PROVIDER_REASON",
                    }],
                }
            },
        )

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaises(AICaptionGenerationError):
                client._call("generate_content", Mock(side_effect=provider_error))

        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["schema_field_paths"], "unknown")
        self.assertEqual(extra["schema_reasons"], "unknown")
        self.assertNotIn("PRIVATE_PROVIDER_REASON", repr(log_error.call_args))
        self.assertNotIn("secret_token", repr(log_error.call_args))
        self.assertNotIn("do not log", repr(log_error.call_args))
        client.close()

    def test_unrecognized_and_missing_provider_statuses_are_logged_as_unknown(self):
        provider_errors = (
            errors.APIError(
                code=400,
                response_json={
                    "error": {
                        "status": "INVALID_ARGUMENT private text",
                        "message": "do not log this message",
                    }
                },
            ),
            errors.APIError(
                code=400,
                response_json={"error": {"message": "do not log this either"}},
            ),
        )

        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()

        for provider_error in provider_errors:
            with self.subTest(provider_status=provider_error.status):
                with patch("apps.ai.gemini_client.logger.error") as log_error:
                    with self.assertRaisesRegex(
                        AICaptionGenerationError, "Gemini service could not generate"
                    ):
                        client._call(
                            "generate_content", Mock(side_effect=provider_error)
                        )

                extra = log_error.call_args.kwargs["extra"]
                self.assertEqual(extra["provider_status"], "unknown")
                self.assertEqual(extra["failure_category"], "provider_http_error")
                self.assertEqual(extra["http_status"], 400)
                self.assertNotIn("do not log", repr(log_error.call_args))
                self.assertNotIn("private text", repr(log_error.call_args))

        client.close()

    def test_provider_status_does_not_change_503_mapping_or_safe_response(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.ClientError(
            code=503,
            response_json={
                "error": {
                    "status": "UNAVAILABLE",
                    "message": "private outage detail",
                }
            },
        )

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaises(AICaptionProviderUnavailable) as raised:
                client._call("generate_content", Mock(side_effect=provider_error))

        self.assertEqual(
            str(raised.exception),
            "The AI caption service is temporarily unavailable. Please try again shortly.",
        )
        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["provider_status"], "UNAVAILABLE")
        self.assertEqual(extra["http_status"], 503)
        self.assertEqual(extra["failure_category"], "provider_unavailable")
        self.assertNotIn("private outage detail", repr(log_error.call_args))
        client.close()

    def test_503_provider_error_maps_to_safe_temporary_unavailable_error(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.APIError(
            code=503,
            response_json={"error": {"status": "UNAVAILABLE", "message": "private details"}},
        )

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaisesRegex(
                AICaptionProviderUnavailable, "temporarily unavailable"
            ) as raised:
                client._call("generate_content", Mock(side_effect=provider_error))

        self.assertNotIn("private details", str(raised.exception))
        extra = log_error.call_args.kwargs["extra"]
        self.assertEqual(extra["failure_category"], "provider_unavailable")
        self.assertEqual(extra["http_status"], 503)
        self.assertNotIn("private details", repr(log_error.call_args))
        client.close()

    def test_authentication_provider_error_keeps_generic_safe_mapping(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()
        provider_error = errors.APIError(
            code=403,
            response_json={"error": {"status": "PERMISSION_DENIED", "message": "private details"}},
        )

        with self.assertRaisesRegex(
            AICaptionGenerationError, "Gemini service could not generate"
        ) as raised:
            client._call("generate_content", Mock(side_effect=provider_error))

        self.assertNotIsInstance(raised.exception, AICaptionProviderUnavailable)
        self.assertNotIn("private details", str(raised.exception))
        client.close()

    def test_connection_error_is_mapped_without_logging_raw_exception(self):
        with patch("apps.ai.gemini_client.genai.Client"):
            client = GeminiClient()

        with patch("apps.ai.gemini_client.logger.error") as log_error:
            with self.assertRaisesRegex(AICaptionGenerationError, "Unable to reach"):
                client._call(
                    "files_upload",
                    Mock(side_effect=httpx2.ConnectError("sensitive connection text")),
                )

        self.assertEqual(
            log_error.call_args.kwargs["extra"]["failure_category"],
            "connection_failure",
        )
        self.assertNotIn("sensitive connection text", repr(log_error.call_args))
        client.close()


class GeminiCaptionServiceTests(SimpleTestCase):
    def setUp(self):
        self.fake = FakeGeminiClient()
        self.service = GeminiCaptionService(
            client=self.fake,
            poll_delay_seconds=0,
            sleep=lambda _: None,
        )

    def generate(self, **overrides):
        kwargs = {
            "image_bytes": b"normalized-image-bytes",
            "image_mime_type": "image/jpeg",
            "message": "Describe the poster.",
            "messages": [],
            "hashtag_count": 2,
        }
        kwargs.update(overrides)
        return self.service.generate(**kwargs)

    @staticmethod
    def mapped_provider_error(provider_error):
        with patch("apps.ai.gemini_client.logger.error"):
            try:
                GeminiClient._raise_safe_error("generate_content", provider_error)
            except AICaptionGenerationError as mapped_error:
                return mapped_error
        raise AssertionError("Expected Gemini provider error mapping to raise")

    @classmethod
    def unavailable_error(cls):
        return cls.mapped_provider_error(errors.APIError(
            code=503,
            response_json={
                "error": {"status": "UNAVAILABLE", "message": "private provider detail"}
            },
        ))

    @classmethod
    def api_error(cls, status_code, provider_status):
        return cls.mapped_provider_error(errors.APIError(
            code=status_code,
            response_json={
                "error": {"status": provider_status, "message": "private provider detail"}
            },
        ))

    def test_503_unavailable_retries_generation_once_with_same_inputs_and_cleanup_afterward(self):
        first_error = self.unavailable_error()
        self.fake.generate_errors = [first_error, None]
        retry_sleep = Mock()
        self.service.sleep = retry_sleep

        images = [
            {"image_bytes": b"first-slide", "image_mime_type": "image/jpeg"},
            {"image_bytes": b"second-slide", "image_mime_type": "image/png"},
        ]
        result = self.generate(image_bytes=None, image_mime_type=None, images=images)

        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertEqual(self.fake.generate_content_call_count, 2)
        self.assertEqual(self.fake.uploaded_file_payloads, [b"first-slide", b"second-slide"])
        self.assertEqual(len(self.fake.uploaded_files), 2)
        self.assertEqual(self.fake.deleted_names_at_generation, [[], []])
        self.assertEqual(self.fake.deleted_names, ["files/test-image", "files/test-image-2"])
        retry_sleep.assert_called_once_with(1.25)

        first_request, second_request = self.fake.generate_kwargs_history
        self.assertEqual(first_request["model"], second_request["model"])
        self.assertEqual(first_request["contents"], second_request["contents"])
        self.assertIs(first_request["contents"], second_request["contents"])
        self.assertEqual(first_request["config"], second_request["config"])
        self.assertIs(first_request["config"], second_request["config"])

    def test_503_without_unavailable_provider_status_is_not_retried(self):
        mapped_error = self.mapped_provider_error(errors.APIError(
            code=503,
            response_json={"error": {"status": "UNKNOWN", "message": "private detail"}},
        ))
        self.fake.generate_errors = [mapped_error, None]
        retry_sleep = Mock()
        self.service.sleep = retry_sleep

        with self.assertRaises(AICaptionProviderUnavailable) as raised:
            self.generate()

        self.assertIs(raised.exception, mapped_error)
        self.assertEqual(self.fake.generate_content_call_count, 1)
        retry_sleep.assert_not_called()
        self.assertEqual(self.fake.deleted_names, ["files/test-image"])

    def test_second_503_unavailable_propagates_and_cleans_up_after_both_attempts(self):
        first_error = self.unavailable_error()
        second_error = self.unavailable_error()
        self.fake.generate_errors = [first_error, second_error]
        retry_sleep = Mock()
        self.service.sleep = retry_sleep

        with self.assertRaises(AICaptionProviderUnavailable) as raised:
            self.generate()

        self.assertIs(raised.exception, second_error)
        self.assertEqual(self.fake.generate_content_call_count, 2)
        self.assertEqual(len(self.fake.uploaded_files), 1)
        retry_sleep.assert_called_once_with(1.25)
        self.assertEqual(self.fake.deleted_names_at_generation, [[], []])
        self.assertEqual(self.fake.deleted_names, ["files/test-image"])

    def test_non_503_provider_statuses_are_not_retried(self):
        for status_code, provider_status in (
            (400, "INVALID_ARGUMENT"),
            (401, "UNAUTHENTICATED"),
            (403, "PERMISSION_DENIED"),
            (429, "RESOURCE_EXHAUSTED"),
        ):
            with self.subTest(status_code=status_code):
                self.fake = FakeGeminiClient()
                self.service = GeminiCaptionService(
                    client=self.fake,
                    poll_delay_seconds=0,
                    sleep=Mock(),
                )
                mapped_error = self.api_error(status_code, provider_status)
                self.fake.generate_errors = [mapped_error, None]

                with self.assertRaises(AICaptionGenerationError) as raised:
                    self.generate()

                self.assertIs(raised.exception, mapped_error)
                self.assertEqual(self.fake.generate_content_call_count, 1)
                self.assertEqual(len(self.fake.uploaded_files), 1)
                self.assertEqual(self.fake.deleted_names, ["files/test-image"])
                self.service.sleep.assert_not_called()

    def test_connection_and_timeout_errors_are_not_retried(self):
        provider_errors = (
            httpx2.ConnectError("sensitive connection detail"),
            httpx2.ReadTimeout("sensitive timeout detail"),
        )
        for provider_error in provider_errors:
            with self.subTest(exception=type(provider_error).__name__):
                self.fake = FakeGeminiClient()
                self.service = GeminiCaptionService(
                    client=self.fake,
                    poll_delay_seconds=0,
                    sleep=Mock(),
                )
                mapped_error = self.mapped_provider_error(provider_error)
                self.fake.generate_errors = [mapped_error, None]

                with self.assertRaises(AICaptionGenerationError) as raised:
                    self.generate()

                self.assertIs(raised.exception, mapped_error)
                self.assertEqual(self.fake.generate_content_call_count, 1)
                self.assertEqual(len(self.fake.uploaded_files), 1)
                self.assertEqual(self.fake.deleted_names, ["files/test-image"])
                self.service.sleep.assert_not_called()

    def test_upload_receives_open_underlying_binary_stream(self):
        self.generate()

        self.assertTrue(self.fake.uploaded_file_is_io_base)
        self.assertTrue(self.fake.uploaded_file_was_open_during_upload)
        self.assertTrue(self.fake.uploaded_file.closed)

    def test_response_validation_failures_emit_bounded_safe_diagnostics(self):
        invalid_hashtags = json.loads(valid_gemini_json())
        invalid_hashtags["hashtags"] = ["#valid", "invalid tag"]

        too_long_caption = json.loads(valid_gemini_json())
        too_long_caption["caption"] = "A" * 2200

        duplicate_info = json.loads(valid_gemini_json())
        duplicate_info["extracted_info"]["sections"][0]["items"].append(
            duplicate_info["extracted_info"]["sections"][0]["items"][0].copy()
        )

        cases = [
            ("not-json user content", None, "invalid_response", "response_parsing"),
            (valid_gemini_json(hashtag_count=1), None, "hashtag_count_mismatch", "response_validation"),
            (json.dumps(invalid_hashtags), None, "invalid_hashtags", "response_validation"),
            (json.dumps(too_long_caption), None, "caption_length_exceeded", "response_validation"),
            (json.dumps(duplicate_info), None, "invalid_extracted_info", "response_parsing"),
            ("not-json patch content", valid_gemini_json(), "invalid_patch", "patch_parsing"),
        ]

        for raw_response, previous, expected_category, expected_stage in cases:
            with self.subTest(category=expected_category):
                self.fake.response = SimpleNamespace(text=raw_response)
                with diagnostic_request_context("b" * 32):
                    with self.assertLogs("apps.ai.gemini_client", level="ERROR") as captured:
                        with self.assertRaises(AICaptionGenerationError):
                            self.generate(previous_result=json.loads(previous) if previous else None)

                diagnostic = captured.records[0]
                self.assertEqual(diagnostic.request_id, "b" * 32)
                self.assertEqual(diagnostic.operation, "response_processing")
                self.assertEqual(diagnostic.failure_category, expected_category)
                self.assertEqual(diagnostic.processing_stage, expected_stage)
                self.assertNotIn("not-json user content", captured.output[0])
                self.assertNotIn("not-json patch content", captured.output[0])

    def test_response_parsing_logs_only_bounded_pydantic_locations_and_codes(self):
        response = json.loads(valid_prompt_only_gemini_json())
        response["caption"] = "PRIVATE_CAPTION_SENTINEL"
        response["extracted_info"]["sections"][0]["items"][0].update({
            "label": {"private": "PRIVATE_EXTRACTED_VALUE"},
            "value": {"private": "PRIVATE_EXTRACTED_VALUE"},
            "source": "PRIVATE_PROMPT_SENTINEL",
        })
        self.fake.response = SimpleNamespace(text=json.dumps(response))

        with diagnostic_request_context("c" * 32):
            with self.assertLogs("apps.ai.gemini_client", level="ERROR") as captured:
                with self.assertRaises(AICaptionGenerationError):
                    self.generate(
                        image_bytes=None,
                        image_mime_type=None,
                        message="PRIVATE_REEL_SCRIPT_SENTINEL",
                    )

        diagnostic = captured.records[0]
        self.assertEqual(diagnostic.failure_category, "invalid_extracted_info")
        self.assertEqual(diagnostic.processing_stage, "response_parsing")
        self.assertEqual(
            diagnostic.pydantic_error_paths.split("|"),
            [
                "extracted_info.sections[0].items[0].label",
                "extracted_info.sections[0].items[0].value",
                "extracted_info.sections[0].items[0].source",
            ],
        )
        self.assertEqual(
            diagnostic.pydantic_error_types.split("|"),
            ["string_type", "string_type", "literal_error"],
        )
        self.assertEqual(
            diagnostic.pydantic_error_kinds.split("|"),
            ["type_mismatch", "type_mismatch", "constraint"],
        )
        formatted = GeminiDiagnosticFormatter(
            settings.LOGGING["formatters"]["gemini_diagnostic"]["format"]
        ).format(diagnostic)
        self.assertIn("failure_category=invalid_extracted_info", formatted)
        self.assertIn("processing_stage=response_parsing", formatted)
        self.assertIn("pydantic_error_types=string_type|string_type|literal_error", formatted)
        for sensitive_text in (
            "PRIVATE_CAPTION_SENTINEL",
            "PRIVATE_EXTRACTED_VALUE",
            "PRIVATE_PROMPT_SENTINEL",
            "PRIVATE_REEL_SCRIPT_SENTINEL",
        ):
            self.assertNotIn(sensitive_text, captured.output[0])
            self.assertNotIn(sensitive_text, formatted)
        self.assertLessEqual(len(diagnostic.pydantic_error_paths.split("|")), 3)
        self.assertTrue(all(len(path) <= 256 for path in diagnostic.pydantic_error_paths.split("|")))

    def test_prompt_only_missing_and_null_extracted_info_are_distinguished_safely(self):
        cases = (
            ("missing", "missing", "missing"),
            ("null", "model_type", "null"),
        )
        for input_kind, expected_type, expected_kind in cases:
            with self.subTest(input_kind=input_kind):
                response = json.loads(valid_prompt_only_gemini_json())
                if input_kind == "missing":
                    response.pop("extracted_info")
                else:
                    response["extracted_info"] = None
                self.fake.response = SimpleNamespace(text=json.dumps(response))

                with self.assertLogs("apps.ai.gemini_client", level="ERROR") as captured:
                    with self.assertRaises(AICaptionGenerationError):
                        self.generate(
                            image_bytes=None,
                            image_mime_type=None,
                            message="PRIVATE_PROMPT_SENTINEL",
                        )

                diagnostic = captured.records[0]
                self.assertEqual(diagnostic.failure_category, "invalid_extracted_info")
                self.assertEqual(diagnostic.processing_stage, "response_parsing")
                self.assertEqual(diagnostic.pydantic_error_paths, "extracted_info")
                self.assertEqual(diagnostic.pydantic_error_types, expected_type)
                self.assertEqual(diagnostic.pydantic_error_kinds, expected_kind)
                self.assertNotIn("PRIVATE_PROMPT_SENTINEL", captured.output[0])

    def test_pydantic_diagnostic_formatter_rejects_unallowlisted_values(self):
        record = logging.LogRecord(
            "apps.ai.gemini_client",
            logging.ERROR,
            __file__,
            1,
            "private content must not be emitted",
            (),
            None,
        )
        record.request_id = "d" * 32
        record.operation = "response_processing"
        record.failure_category = "invalid_extracted_info"
        record.processing_stage = "response_parsing"
        record.exception_class = "AICaptionGenerationError"
        record.http_status = None
        record.provider_status = "unknown"
        record.schema_field_paths = "unknown"
        record.schema_reasons = "unknown"
        record.pydantic_error_paths = (
            "extracted_info.sections[0].items[0].value|extracted_info.private_token"
        )
        record.pydantic_error_types = "string_type|private_error_code"
        record.pydantic_error_kinds = "type_mismatch|private_kind"

        formatted = GeminiDiagnosticFormatter(
            settings.LOGGING["formatters"]["gemini_diagnostic"]["format"]
        ).format(record)

        self.assertIn("extracted_info.sections[0].items[0].value", formatted)
        self.assertIn("pydantic_error_paths=extracted_info.sections[0].items[0].value", formatted)
        self.assertIn("pydantic_error_types=string_type", formatted)
        self.assertIn("pydantic_error_kinds=type_mismatch", formatted)
        for unsafe_value in ("private_token", "private_error_code", "private_kind", "private content"):
            self.assertNotIn(unsafe_value, formatted)

    def test_unexpected_post_generation_error_has_safe_validation_diagnostic(self):
        class PrivateResponseFailure:
            @property
            def text(self):
                raise RuntimeError("private prompt and image URI")

        self.fake.response = PrivateResponseFailure()
        with diagnostic_request_context("c" * 32):
            with self.assertLogs("apps.ai.gemini_client", level="ERROR") as captured:
                with self.assertRaises(AICaptionGenerationError):
                    self.generate()

        diagnostic = captured.records[0]
        self.assertEqual(diagnostic.request_id, "c" * 32)
        self.assertEqual(diagnostic.failure_category, "unknown_validation_failure")
        self.assertEqual(diagnostic.processing_stage, "response_processing")
        self.assertNotIn("private prompt", captured.output[0])
        self.assertNotIn("image URI", captured.output[0])

    def test_prompt_only_generation_does_not_upload_or_attach_an_image(self):
        self.fake.response = SimpleNamespace(text=valid_prompt_only_gemini_json())

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            message="Create a caption from this new product launch script.",
        )

        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertIsNone(self.fake.uploaded_file)
        self.assertEqual(self.fake.deleted_names, [])
        self.assertEqual(
            " ".join(self.fake.generate_kwargs["config"].system_instruction.split()),
            " ".join(GEMINI_TEXT_SYSTEM_INSTRUCTIONS.split()),
        )
        text_instructions = " ".join(GEMINI_TEXT_SYSTEM_INSTRUCTIONS.split())
        self.assertIn("mark its source as \"prompt\"", text_instructions)
        self.assertIn("omit missing optional information without warnings", text_instructions.lower())
        self.assertIn("lowercase snake_case identifier of at most 100 characters", text_instructions)
        self.assertIn("first character must be a lowercase letter", text_instructions)
        self.assertIn("lowercase letters, numbers, or underscores", text_instructions)
        self.assertIn('Use "other" when no meaningful category can be identified', text_instructions)
        parts = self.fake.generate_kwargs["contents"][0].parts
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].text,
                         "Create a caption from this new product launch script.\n\nReturn exactly 2 hashtags.")

    def test_prompt_only_poster_and_reel_generation_accept_valid_snake_case_categories(self):
        cases = (
            ("Write a caption using these poster details: Summer Jewellery Offer.", "summer_jewellery_offer"),
            ("Turn this office trip Reel script into a caption: We are leaving for Ooty tomorrow.", "office_trip"),
        )
        for prompt, category in cases:
            with self.subTest(category=category):
                response = json.loads(valid_prompt_only_gemini_json())
                response["extracted_info"]["category"] = category
                self.fake.response = SimpleNamespace(text=json.dumps(response))

                result = self.generate(
                    image_bytes=None,
                    image_mime_type=None,
                    message=prompt,
                )

                self.assertEqual(result["extracted_info"]["category"], category)
                self.assertIsNone(self.fake.uploaded_file)
                self.assertEqual(
                    self.fake.generate_kwargs["config"].system_instruction,
                    GEMINI_TEXT_SYSTEM_INSTRUCTIONS,
                )

    def test_prompt_only_missing_category_uses_other_fallback(self):
        response = json.loads(valid_prompt_only_gemini_json())
        response["extracted_info"].pop("category")
        self.fake.response = SimpleNamespace(text=json.dumps(response))

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            message="Write a caption for a local festival announcement.",
        )

        self.assertEqual(result["extracted_info"]["category"], "other")

    def test_prompt_only_invalid_category_is_rejected(self):
        response = json.loads(valid_prompt_only_gemini_json())
        response["extracted_info"]["category"] = "Reel Script"
        self.fake.response = SimpleNamespace(text=json.dumps(response))

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.generate(
                image_bytes=None,
                image_mime_type=None,
                message="Create a caption from this Reel script.",
            )

    def test_image_prompt_requires_dynamic_category_and_source_accurate_sections(self):
        instructions = " ".join(GEMINI_SYSTEM_INSTRUCTIONS.split())

        self.assertIn("Carefully analyze the uploaded poster", instructions)
        self.assertIn("complete, engaging, ready-to-publish promotional caption", instructions)
        self.assertIn("all materially relevant, readable poster facts", instructions)
        self.assertIn("rather than repeating the extracted information as a raw list", instructions)
        for detail in (
            "phone numbers", "dates", "locations", "prices", "qualifications",
            "vacancies", "event details", "offers", "contact information",
        ):
            self.assertIn(detail, instructions)
        self.assertIn("Preserve Tamil, English, and Tanglish wording appropriately", instructions)
        self.assertIn("Follow the user's hashtag preferences", instructions)
        self.assertIn("within 2,200 characters", instructions)
        self.assertIn("identify its content type and main purpose", instructions)
        self.assertIn("Do not force the same template on every poster", instructions)
        self.assertIn("Use this adaptive guidance, not a rigid template", instructions)
        for content_type in (
            "Hiring:", "Gold or silver rates:", "Festivals or greetings:",
            "Product promotions:", "Offers or discounts:", "Events or trips:",
        ):
            self.assertIn(content_type, instructions)
        self.assertIn("readable bullets", instructions)
        self.assertIn("Include a CTA only when the poster or user prompt supports one", instructions)
        self.assertIn("absent from the poster or user prompt", instructions)
        self.assertIn("Do not guess unreadable, ambiguous, or conflicting information", instructions)
        self.assertIn("Keep extracted_info as a separate structured response field", instructions)
        self.assertIn("Identify the poster's category dynamically", instructions)
        self.assertIn("context-appropriate headings and labels", instructions)
        self.assertIn("Each item must identify its source as \"poster\" or \"prompt\"", instructions)
        self.assertIn("Omit absent optional information without warning", instructions)
        self.assertIn("Treat promotional slogans as slogans, not factual features", instructions)
        self.assertIn("Never invent a brand", instructions)

        result = self.generate(image_bytes=b"poster", message="Describe this poster.")
        config = self.fake.generate_kwargs["config"]
        self.assertEqual(config.system_instruction, GEMINI_SYSTEM_INSTRUCTIONS)
        self.assertEqual(config.response_mime_type, "application/json")
        self.assertEqual(
            list(GeminiCaptionSchema.model_fields),
            ["caption", "hashtags", "extracted_info", "warnings"],
        )
        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertIn("sections", result["extracted_info"])
        self.assertEqual(
            result["extracted_info"]["sections"][0]["items"][0]["value"],
            "A visible product",
        )

    def test_image_with_prompt_uses_full_image_generation_instruction(self):
        self.generate(
            image_bytes=b"poster",
            message="Use a warm tone and include the visible event date.",
        )

        config = self.fake.generate_kwargs["config"]
        self.assertEqual(config.system_instruction, GEMINI_SYSTEM_INSTRUCTIONS)
        self.assertIn(
            "Use a warm tone and include the visible event date.",
            self.fake.generate_kwargs["contents"][-1].parts[0].text,
        )

    def test_prompt_only_follow_up_uses_patch_merge_without_an_image(self):
        self.fake.response = SimpleNamespace(text=valid_prompt_only_gemini_json())
        base = self.generate(
            image_bytes=None,
            image_mime_type=None,
            message="Create a caption for our product launch.",
        )
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["caption"], caption="A shorter product launch caption."
        ))

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            message="Make it shorter.",
            messages=[
                {"role": "user", "content": "Create a caption for our product launch."},
                {"role": "assistant", "content": f"Caption: {base['caption']}"},
            ],
            previous_result=base,
        )

        self.assertEqual(result["caption"], "A shorter product launch caption.")
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"], base["extracted_info"])
        self.assertIsNone(self.fake.uploaded_file)
        self.assertEqual(self.fake.deleted_names, [])
        self.assertEqual(
            self.fake.generate_kwargs["config"].system_instruction,
            GEMINI_PATCH_SYSTEM_INSTRUCTIONS,
        )

    def test_patch_instruction_prioritizes_user_request_and_maps_changed_preferences(self):
        instructions = " ".join(GEMINI_PATCH_SYSTEM_INSTRUCTIONS.split())

        self.assertIn("latest explicit user-authored follow-up has highest priority", instructions)
        self.assertIn("only when they do not conflict with the user's explicit instructions", instructions)
        self.assertIn("UI preferences that are not identified as changed are defaults", instructions)
        self.assertIn("tone, caption length, and emoji preferences to the caption only", instructions)
        self.assertIn("hashtag preference and the effective hashtag count to hashtags only", instructions)
        self.assertIn("effective hashtag count provided by the application is authoritative", instructions)
        self.assertIn("Preserve all facts in an edited caption", instructions)
        self.assertIn("Preference text in earlier conversation turns is historical", instructions)
        self.assertIn("A preference-only edit must never change extracted_info", instructions)

    def test_explicit_hashtag_count_override_updates_only_hashtags(self):
        self.fake.response = SimpleNamespace(text=valid_gemini_json(hashtag_count=5))
        base = self.generate(hashtag_count=5)
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["hashtags"],
            hashtags=[f"#new{index}" for index in range(1, 8)],
        ))

        result = self.generate(
            previous_result=base,
            hashtag_count=7,
            messages=[
                {"role": "user", "content": "Create a caption."},
                {"role": "assistant", "content": "Caption: Current caption"},
            ],
            message="Generate exactly 7 hashtags.",
        )

        self.assertEqual(len(result["hashtags"]), 7)
        self.assertEqual(result["hashtag_count"], 7)
        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["extracted_info"], base["extracted_info"])
        self.assertEqual(
            self.fake.generate_kwargs["config"].system_instruction,
            GEMINI_PATCH_SYSTEM_INSTRUCTIONS,
        )
        self.assertIn("Return exactly 7 hashtags", self.fake.generate_kwargs["contents"][-1].parts[0].text)

    def test_service_records_successful_stage_timings_without_sensitive_content(self):
        with self.assertLogs("apps.ai.gemini_performance", level="INFO") as captured:
            self.generate(
                image_bytes=b"PRIVATE_IMAGE_BYTES",
                message="PRIVATE_USER_PROMPT",
            )

        formatted = [
            GeminiPerformanceFormatter().format(record)
            for record in captured.records
        ]
        operations = {record.operation for record in captured.records}
        self.assertTrue({
            "temporary_image_preparation",
            "file_state_polling",
            "remote_file_cleanup",
            "gemini_service_total",
        }.issubset(operations))
        for record in captured.records:
            self.assertGreaterEqual(record.elapsed_ms, 0)
        for line in formatted:
            self.assertNotIn("PRIVATE_IMAGE_BYTES", line)
            self.assertNotIn("PRIVATE_USER_PROMPT", line)
            self.assertNotIn("generativelanguage.googleapis.com", line)
            self.assertNotIn("test-image", line)

    def test_failed_generation_records_duration_and_cleanup_duration(self):
        self.fake.generate_error = AICaptionGenerationError("safe provider failure")

        with self.assertLogs("apps.ai.gemini_performance", level="INFO") as captured:
            with self.assertRaisesRegex(AICaptionGenerationError, "safe provider failure"):
                self.generate()

        records_by_operation = {
            record.operation: record for record in captured.records
        }
        self.assertEqual(
            records_by_operation["remote_file_cleanup"].failure_category,
            "success",
        )
        self.assertGreaterEqual(
            records_by_operation["remote_file_cleanup"].elapsed_ms,
            0,
        )
        self.assertEqual(
            records_by_operation["gemini_service_total"].failure_category,
            "failure",
        )
        self.assertGreaterEqual(
            records_by_operation["gemini_service_total"].elapsed_ms,
            0,
        )

    def test_total_polling_duration_is_recorded_after_each_poll(self):
        self.fake.upload_state = "PROCESSING"
        self.fake.poll_states = ["PROCESSING", "ACTIVE"]

        with self.assertLogs("apps.ai.gemini_performance", level="INFO") as captured:
            self.generate()

        polling_record = next(
            record for record in captured.records
            if record.operation == "file_state_polling"
        )
        self.assertEqual(polling_record.failure_category, "success")
        self.assertEqual(len(self.fake.get_names), 2)
        self.assertGreaterEqual(polling_record.elapsed_ms, 0)

    def test_uploads_active_image_generates_json_and_deletes_remote_file(self):
        with override_settings(GEMINI_MODEL="gemini-3.5-flash-lite"):
            result = self.generate()

        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertEqual(result["hashtags"], ["#tag1", "#tag2"])
        self.assertEqual(result["hashtag_count"], 2)
        self.assertEqual(self.fake.deleted_names, ["files/test-image"])
        self.assertTrue(self.fake.uploaded_file.closed)
        self.assertEqual(self.fake.generate_kwargs["model"], "gemini-3.5-flash-lite")
        self.assertEqual(
            self.fake.generate_kwargs["config"].response_mime_type,
            "application/json",
        )
        self.assertIsInstance(
            self.fake.generate_kwargs["config"].response_schema, dict
        )
        self.assertEqual(
            self.fake.generate_kwargs["config"].max_output_tokens,
            1_200,
        )
        content = self.fake.generate_kwargs["contents"][0]
        self.assertIsInstance(content, types.Content)
        self.assertEqual(content.parts[-1].file_data.file_uri,
                         "https://generativelanguage.googleapis.com/v1beta/files/test-image")
        self.assertNotIn("uri", result)

    def test_carousel_uploads_in_order_and_generates_once_with_all_image_parts(self):
        self.fake.upload_states = ["PROCESSING", "PROCESSING", "PROCESSING"]
        self.fake.poll_states = ["ACTIVE", "ACTIVE", "ACTIVE"]
        carousel_images = [
            {"image_bytes": b"first-slide", "image_mime_type": "image/jpeg"},
            {"image_bytes": b"second-slide", "image_mime_type": "image/webp"},
            {"image_bytes": b"third-slide", "image_mime_type": "image/png"},
        ]

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            images=carousel_images,
            message="Write one caption for this carousel.",
        )

        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertEqual(
            self.fake.uploaded_file_payloads,
            [b"first-slide", b"second-slide", b"third-slide"],
        )
        self.assertTrue(all(file.closed for file in self.fake.uploaded_files))
        self.assertEqual(
            self.fake.deleted_names,
            ["files/test-image", "files/test-image-2", "files/test-image-3"],
        )
        self.assertEqual(
            self.fake.get_names,
            ["files/test-image", "files/test-image-2", "files/test-image-3"],
        )
        self.assertEqual(self.fake.generate_content_call_count, 1)
        self.assertEqual(len(self.fake.generate_kwargs["contents"]), 1)
        self.assertEqual(len(self.fake.generate_kwargs["contents"][0].parts), 4)
        self.assertEqual(
            [part.file_data.file_uri for part in self.fake.generate_kwargs["contents"][0].parts[1:]],
            [
                "https://generativelanguage.googleapis.com/v1beta/files/test-image",
                "https://generativelanguage.googleapis.com/v1beta/files/test-image-2",
                "https://generativelanguage.googleapis.com/v1beta/files/test-image-3",
            ],
        )
        self.assertIn(
            "one unified caption for the complete carousel",
            self.fake.generate_kwargs["config"].system_instruction,
        )

    def test_later_carousel_upload_failure_cleans_up_every_known_file(self):
        self.fake.upload_error_on_call = 2

        with self.assertRaises(AICaptionGenerationError):
            self.generate(
                image_bytes=None,
                image_mime_type=None,
                images=[
                    {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                    {"image_bytes": b"second", "image_mime_type": "image/png"},
                ],
            )

        self.assertEqual(self.fake.deleted_names, ["files/test-image"])
        self.assertTrue(all(file.closed for file in self.fake.uploaded_files))
        self.assertIsNone(self.fake.generate_kwargs)

    def test_first_carousel_upload_failure_has_no_unreturned_file_to_delete(self):
        self.fake.upload_error_on_call = 1

        with self.assertRaises(AICaptionGenerationError):
            self.generate(
                image_bytes=None,
                image_mime_type=None,
                images=[
                    {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                    {"image_bytes": b"second", "image_mime_type": "image/png"},
                ],
            )

        self.assertEqual(self.fake.deleted_names, [])
        self.assertIsNone(self.fake.generate_kwargs)

    def test_carousel_polling_failure_cleans_up_all_successfully_uploaded_files(self):
        self.fake.upload_states = ["ACTIVE", "FAILED"]

        with self.assertRaises(AICaptionGenerationError):
            self.generate(
                image_bytes=None,
                image_mime_type=None,
                images=[
                    {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                    {"image_bytes": b"second", "image_mime_type": "image/png"},
                ],
            )

        self.assertEqual(
            self.fake.deleted_names,
            ["files/test-image", "files/test-image-2"],
        )
        self.assertIsNone(self.fake.generate_kwargs)

    def test_carousel_generation_failure_cleans_up_all_uploaded_files(self):
        self.fake.generate_error = RuntimeError("mock generation failure")

        with self.assertRaises(AICaptionGenerationError):
            self.generate(
                image_bytes=None,
                image_mime_type=None,
                images=[
                    {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                    {"image_bytes": b"second", "image_mime_type": "image/png"},
                ],
            )

        self.assertEqual(
            self.fake.deleted_names,
            ["files/test-image", "files/test-image-2"],
        )

    def test_carousel_follow_up_reuploads_all_images_and_preserves_patch_merge(self):
        previous_result = GeminiCaptionService._validate_response(
            valid_gemini_json(2), 2
        )
        self.fake.response = SimpleNamespace(text=valid_patch_json())

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            images=[
                {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                {"image_bytes": b"second", "image_mime_type": "image/png"},
            ],
            previous_result=previous_result,
            messages=[
                {"role": "user", "content": "Create a carousel caption."},
                {"role": "assistant", "content": "Previous caption."},
            ],
            message="Keep the current caption.",
        )

        self.assertEqual(result["caption"], previous_result["caption"])
        self.assertEqual(result["hashtags"], previous_result["hashtags"])
        self.assertEqual(len(self.fake.uploaded_files), 2)
        contents = self.fake.generate_kwargs["contents"]
        self.assertEqual([content.role for content in contents], ["user", "model", "user"])
        self.assertEqual(len(contents[0].parts), 1)
        self.assertEqual(len(contents[1].parts), 1)
        self.assertEqual(len(contents[2].parts), 3)
        self.assertTrue(contents[2].parts[0].text.startswith("Keep the current caption."))
        self.assertEqual(
            [part.file_data.file_uri for part in contents[2].parts[1:]],
            [
                "https://generativelanguage.googleapis.com/v1beta/files/test-image",
                "https://generativelanguage.googleapis.com/v1beta/files/test-image-2",
            ],
        )
        self.assertIn(
            "one unified caption for the complete carousel",
            self.fake.generate_kwargs["config"].system_instruction,
        )
        self.assertEqual(
            self.fake.deleted_names,
            ["files/test-image", "files/test-image-2"],
        )

    def test_one_carousel_delete_failure_does_not_prevent_remaining_cleanup(self):
        self.fake.delete_error_names.add("files/test-image")

        result = self.generate(
            image_bytes=None,
            image_mime_type=None,
            images=[
                {"image_bytes": b"first", "image_mime_type": "image/jpeg"},
                {"image_bytes": b"second", "image_mime_type": "image/png"},
            ],
        )

        self.assertEqual(result["caption"], "A clear caption from the poster.")
        self.assertEqual(
            self.fake.deleted_names,
            ["files/test-image", "files/test-image-2"],
        )

    def test_full_and_patch_provider_schemas_omit_nested_dynamic_array_bounds(self):
        gemini_config = types.GenerateContentConfig(response_schema=GeminiCaptionService._build_gemini_response_schema())
        gemini_serialized = _transformers.t_schema(None, gemini_config.response_schema).model_dump(
            by_alias=True, exclude_none=True
        )
        self.assertEqual(
            list(gemini_serialized["properties"]),
            ["caption", "hashtags", "extracted_info", "warnings"],
        )
        self.assertEqual(
            gemini_serialized["propertyOrdering"],
            ["caption", "hashtags", "extracted_info", "warnings"],
        )
        self.assertEqual(
            gemini_serialized["properties"]["hashtags"]["items"]["type"],
            types.Type.STRING,
        )
        self.assertEqual(
            gemini_serialized["properties"]["extracted_info"]["properties"]["brand"]["nullable"],
            True,
        )
        extracted_properties = gemini_serialized["properties"]["extracted_info"]["properties"]
        self.assertIn("category", extracted_properties)
        self.assertIn("sections", extracted_properties)
        self.assertIn(
            "source",
            extracted_properties["sections"]["items"]["properties"]["items"]["items"]["properties"],
        )
        self.assertNotIn("maxItems", extracted_properties["sections"])
        self.assertNotIn(
            "maxItems",
            extracted_properties["sections"]["items"]["properties"]["items"],
        )
        self.assertEqual(
            extracted_properties["sections"]["items"]["properties"]["items"]["items"]["properties"]["source"]["enum"],
            ["poster", "prompt"],
        )

        def contains_additional_properties(value):
            if isinstance(value, dict):
                return "additionalProperties" in value or any(
                    contains_additional_properties(child)
                    for child in value.values()
                )
            if isinstance(value, list):
                return any(contains_additional_properties(child) for child in value)
            return False

        self.assertFalse(contains_additional_properties(gemini_serialized))

        patch_schema = GeminiCaptionService._build_response_schema(GeminiCaptionPatchSchema)
        patch_config = types.GenerateContentConfig(response_schema=patch_schema)
        patch_serialized = _transformers.t_schema(
            None, patch_config.response_schema
        ).model_dump(by_alias=True, exclude_none=True)
        patch_extracted = patch_serialized["properties"]["extracted_info"]["properties"]
        self.assertNotIn("maxItems", patch_extracted["sections"])
        self.assertNotIn(
            "maxItems",
            patch_extracted["sections"]["items"]["properties"]["items"],
        )
        self.assertEqual(patch_serialized["properties"]["target_fields"]["maxItems"], 12)
        self.assertEqual(patch_serialized["properties"]["caption_replacements"]["maxItems"], 10)

    def test_dynamic_section_and_item_limits_remain_application_validations(self):
        valid_item = {"label": "Label", "value": "Value", "source": "poster"}
        with self.assertRaises(ValidationError):
            GeminiInformationSection.model_validate({
                "heading": "Too many items",
                "items": [dict(valid_item, label=f"Label {index}") for index in range(21)],
            })

        too_many_sections = [
            {"heading": f"Section {index}", "items": []}
            for index in range(13)
        ]
        with self.assertRaises(ValidationError):
            GeminiExtractedInfoSchema.model_validate({"sections": too_many_sections})
        with self.assertRaises(ValidationError):
            GeminiExtractedInfoPatchSchema.model_validate({"sections": too_many_sections})

    def test_follow_up_history_keeps_assistant_messages_as_model_turns(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["address"],
            extracted_info={"address": "Chennai"},
        ))
        self.generate(
            previous_result=base,
            messages=[
                {"role": "user", "content": "Describe the poster."},
                {"role": "assistant", "content": "Caption: A clear caption."},
            ],
            message="Change the address to Chennai.",
        )

        contents = self.fake.generate_kwargs["contents"]
        self.assertEqual([content.role for content in contents], ["user", "model", "user"])
        self.assertIn("Current structured result to edit", contents[-1].parts[0].text)

    def test_address_only_patch_preserves_caption_hashtags_and_other_extracted_fields(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["address"],
            extracted_info={"address": "Chennai"},
        ))
        result = self.generate(previous_result=base, message="Change the address to Chennai.")

        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"]["address"], "Chennai")
        for key in set(base["extracted_info"]) - {"address"}:
            self.assertEqual(result["extracted_info"][key], base["extracted_info"][key])

    def test_dynamic_sections_patch_preserves_caption_and_hashtags(self):
        base = self.generate()
        replacement_sections = [{
            "heading": "Job Details",
            "items": [
                {"label": "Vacancies", "value": "40", "source": "poster"},
                {"label": "Qualification", "value": "Any Degree", "source": "poster"},
            ],
        }]
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["sections"],
            extracted_info={"sections": replacement_sections},
        ))

        result = self.generate(
            previous_result=base,
            message="Update the job details section.",
        )

        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"]["category"], base["extracted_info"]["category"])
        self.assertEqual(result["extracted_info"]["sections"], replacement_sections)

    def test_contact_only_patch_preserves_caption_and_hashtags(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["contact"],
            extracted_info={"contact": "9876543210"},
        ))
        result = self.generate(previous_result=base, message="Change the phone number.")

        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"]["contact"], "9876543210")

    def test_caption_only_patch_preserves_all_extracted_information_and_hashtags(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["caption"], caption="A shorter caption."
        ))
        result = self.generate(previous_result=base, message="Make the caption shorter.")

        self.assertEqual(result["caption"], "A shorter caption.")
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"], base["extracted_info"])

    def test_hashtag_only_patch_preserves_caption_and_extracted_information(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["hashtags"], hashtags=["#newone", "#newtwo"]
        ))
        result = self.generate(previous_result=base, message="Update the hashtags.")

        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["extracted_info"], base["extracted_info"])
        self.assertEqual(result["hashtags"], ["#newone", "#newtwo"])

    def test_price_patch_changes_only_unique_caption_price_reference(self):
        base = self.generate()
        base["caption"] = "Buy today for ₹999 and enjoy the offer."
        base["extracted_info"]["price"] = "₹999"
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["price"],
            extracted_info={"price": "₹1,200"},
            caption_replacements=[{"old_text": "₹999", "new_text": "₹1,200"}],
        ))
        result = self.generate(previous_result=base, message="Change the price to ₹1,200.")

        self.assertEqual(result["caption"], "Buy today for ₹1,200 and enjoy the offer.")
        self.assertEqual(result["extracted_info"]["price"], "₹1,200")
        self.assertEqual(result["hashtags"], base["hashtags"])
        self.assertEqual(result["extracted_info"]["address"], base["extracted_info"]["address"])

    def test_ambiguous_price_patch_returns_clarification_without_changes(self):
        base = self.generate()
        base["caption"] = "₹999 today, or ₹999 tomorrow."
        base["extracted_info"]["price"] = "₹999"
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["price"], extracted_info={"price": "₹1,200"}
        ))
        result = self.generate(previous_result=base, message="Change the price to ₹1,200.")

        self.assertEqual({key: result[key] for key in base}, base)
        self.assertTrue(result["clarification_required"])
        self.assertTrue(result["clarification_question"])

    def test_price_reference_requires_complete_literal_replacement(self):
        base = self.generate()
        base["caption"] = "Save today: $999."
        base["extracted_info"]["price"] = "999"
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["price"], extracted_info={"price": "₹1,200"}
        ))

        result = self.generate(previous_result=base, message="Change the price to ₹1,200.")

        self.assertEqual(result["caption"], base["caption"])
        self.assertEqual(result["extracted_info"]["price"], base["extracted_info"]["price"])
        self.assertTrue(result["clarification_required"])

    def test_empty_patch_preserves_previous_result(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json())

        result = self.generate(previous_result=base, message="Make no changes.")

        self.assertEqual({key: result[key] for key in base}, base)
        self.assertTrue(result["clarification_required"])

    def test_missing_new_price_requests_clarification_without_modifying_result(self):
        base = self.generate()
        base["extracted_info"]["price"] = "₹999"
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["price"], extracted_info={"price": None}
        ))

        result = self.generate(previous_result=base, message="Change the price.")

        self.assertEqual({key: result[key] for key in base}, base)
        self.assertTrue(result["clarification_required"])
        self.assertTrue(result["clarification_question"])

    def test_invalid_patch_fields_are_rejected(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=json.dumps({
            "target_fields": ["address"],
            "extracted_info": {"address": "Chennai"},
            "caption": "Unrequested rewrite.",
        }))

        with self.assertRaisesRegex(AICaptionGenerationError, "outside the requested fields"):
            self.generate(previous_result=base, message="Change the address.")

    def test_multiple_consecutive_patches_merge_from_latest_result(self):
        base = self.generate()
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["address"], extracted_info={"address": "Chennai"}
        ))
        address_result = self.generate(previous_result=base, message="Change address to Chennai.")
        self.fake.response = SimpleNamespace(text=valid_patch_json(
            target_fields=["contact"], extracted_info={"contact": "9876543210"}
        ))
        contact_result = self.generate(
            previous_result=address_result,
            message="Change contact to 9876543210.",
        )

        self.assertEqual(contact_result["caption"], base["caption"])
        self.assertEqual(contact_result["hashtags"], base["hashtags"])
        self.assertEqual(contact_result["extracted_info"]["address"], "Chennai")
        self.assertEqual(contact_result["extracted_info"]["contact"], "9876543210")

    def test_new_extracted_date_venue_and_validity_fields_validate(self):
        response = json.loads(valid_gemini_json())
        response["extracted_info"].update({
            "dates": ["2026-12-25"],
            "event_venue": "Chennai Hall",
            "offer_validity": "Until 31 December",
        })
        result = self.service._validate_response(json.dumps(response), 2)

        self.assertEqual(result["extracted_info"]["dates"], ["2026-12-25"])
        self.assertEqual(result["extracted_info"]["event_venue"], "Chennai Hall")
        self.assertEqual(result["extracted_info"]["offer_validity"], "Until 31 December")

    def test_response_validation_remains_strict_and_cleanup_runs(self):
        response = json.loads(valid_gemini_json())
        response["unexpected"] = "not accepted"
        self.fake.response = SimpleNamespace(text=json.dumps(response))

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.generate()

        self.assertEqual(self.fake.deleted_names, ["files/test-image"])

    def test_processing_file_is_polled_until_active(self):
        self.fake.upload_state = "PROCESSING"
        self.fake.poll_states = ["PROCESSING", "ACTIVE"]

        self.generate()

        self.assertEqual(self.fake.get_names, ["files/test-image", "files/test-image"])
        self.assertIsNotNone(self.fake.generate_kwargs)

    def test_failed_file_state_stops_before_generation_and_cleans_remote_file(self):
        self.fake.upload_state = "FAILED"

        with self.assertRaisesRegex(AICaptionGenerationError, "could not process"):
            self.generate()

        self.assertIsNone(self.fake.generate_kwargs)
        self.assertEqual(self.fake.deleted_names, ["files/test-image"])
        self.assertTrue(self.fake.uploaded_file.closed)

    def test_processing_polling_is_bounded(self):
        self.fake.upload_state = "PROCESSING"
        self.service.poll_attempts = 3

        with self.assertRaisesRegex(AICaptionGenerationError, "still processing"):
            self.generate()

        self.assertEqual(len(self.fake.get_names), 3)
        self.assertIsNone(self.fake.generate_kwargs)
        self.assertEqual(self.fake.deleted_names, ["files/test-image"])

    def test_invalid_json_is_rejected_and_remote_file_is_deleted(self):
        self.fake.response = SimpleNamespace(text="not-json")

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.generate()

        self.assertEqual(self.fake.deleted_names, ["files/test-image"])
        self.assertTrue(self.fake.uploaded_file.closed)

    def test_invalid_response_schema_is_rejected(self):
        self.fake.response = SimpleNamespace(text='{"caption": "missing fields"}')

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.generate()

        self.assertEqual(self.fake.deleted_names, ["files/test-image"])

    def test_dynamic_job_vacancy_information_is_validated_and_preserved(self):
        response_data = json.loads(valid_gemini_json())
        response_data["extracted_info"].update({
            "category": "job_vacancy",
            "sections": [{
                "heading": "Job Details",
                "items": [
                    {"label": "Vacancies", "value": "30", "source": "poster"},
                    {"label": "Educational Qualification", "value": "Any Degree", "source": "poster"},
                ],
            }],
        })

        result = self.service._validate_response(json.dumps(response_data), 2)

        self.assertEqual(result["extracted_info"]["category"], "job_vacancy")
        self.assertEqual(result["extracted_info"]["sections"][0]["heading"], "Job Details")
        self.assertEqual(
            result["extracted_info"]["sections"][0]["items"][1]["label"],
            "Educational Qualification",
        )

    def test_dynamic_categories_are_open_ended_for_product_festival_and_event(self):
        cases = [
            ("product_advertisement", "Product Details", "Material", "Cotton"),
            ("festival_greeting", "Greeting", "Festival", "Diwali"),
            ("community_event", "Event Details", "Entry", "Free"),
        ]
        for category, heading, label, value in cases:
            with self.subTest(category=category):
                response_data = json.loads(valid_gemini_json())
                response_data["extracted_info"].update({
                    "category": category,
                    "sections": [{"heading": heading, "items": [{
                        "label": label,
                        "value": value,
                        "source": "poster",
                    }]}],
                })
                result = self.service._validate_response(json.dumps(response_data), 2)
                self.assertEqual(result["extracted_info"]["category"], category)
                self.assertEqual(result["extracted_info"]["sections"][0]["heading"], heading)

    def test_duplicate_dynamic_items_and_invalid_sources_are_rejected(self):
        response_data = json.loads(valid_gemini_json())
        duplicate = {"label": "Vacancies", "value": "30", "source": "poster"}
        response_data["extracted_info"]["sections"] = [
            {"heading": "Job Details", "items": [duplicate]},
            {"heading": "Requirements", "items": [duplicate]},
        ]
        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.service._validate_response(json.dumps(response_data), 2)

        response_data["extracted_info"]["sections"] = [{
            "heading": "Details",
            "items": [{"label": "Price", "value": "₹999", "source": "unknown"}],
        }]
        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            self.service._validate_response(json.dumps(response_data), 2)

    def test_prompt_only_information_cannot_be_mislabeled_as_poster_extraction(self):
        response_data = json.loads(valid_prompt_only_gemini_json())
        response_data["extracted_info"]["sections"][0]["items"][0]["source"] = "poster"

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid source"):
            self.service._validate_response(
                json.dumps(response_data), 2, has_image=False
            )

        response_data["extracted_info"]["sections"][0]["items"][0]["source"] = "prompt"
        response_data["extracted_info"]["product_or_service"] = "Prompt product"
        result = self.service._validate_response(
            json.dumps(response_data), 2, has_image=False
        )
        self.assertIsNone(result["extracted_info"]["product_or_service"])

    def test_missing_information_warnings_are_removed_but_genuine_warnings_remain(self):
        response_data = json.loads(valid_gemini_json())
        response_data["warnings"] = [
            "Brand name and price were not provided in the source text.",
            "No contact information was provided.",
            "The poster contains conflicting event dates.",
            "The small print is blurry and may be inaccurate.",
        ]

        result = self.service._validate_response(json.dumps(response_data), 2)

        self.assertEqual(result["warnings"], response_data["warnings"][2:])

    def test_empty_dynamic_information_has_no_empty_sections_or_generic_warnings(self):
        response_data = json.loads(valid_gemini_json())
        response_data["extracted_info"].update({"category": "festival_greeting", "sections": []})
        response_data["warnings"] = ["Contact information was not provided."]

        result = self.service._validate_response(json.dumps(response_data), 2)

        self.assertEqual(result["extracted_info"]["sections"], [])
        self.assertEqual(result["warnings"], [])

    def test_dynamic_result_respects_existing_follow_up_payload_size_limit(self):
        response_data = json.loads(valid_gemini_json())
        value = "க" * 500
        response_data["extracted_info"]["sections"] = [
            {
                "heading": f"Details {section_index}",
                "items": [
                    {
                        "label": f"Field {section_index}-{item_index}",
                        "value": value,
                        "source": "poster",
                    }
                    for item_index in range(20)
                ],
            }
            for section_index in range(2)
        ]

        with self.assertRaisesRegex(AICaptionGenerationError, "too much poster information"):
            self.service._validate_response(json.dumps(response_data, ensure_ascii=True), 2)

    def test_legacy_extracted_info_response_remains_accepted(self):
        response_data = json.loads(valid_gemini_json())
        response_data["extracted_info"].pop("category")
        response_data["extracted_info"].pop("sections")

        result = self.service._validate_response(json.dumps(response_data), 2)

        self.assertEqual(result["extracted_info"]["category"], "other")
        self.assertEqual(result["extracted_info"]["sections"], [])

    def test_generation_failure_still_deletes_remote_file_and_closes_local_file(self):
        self.fake.generate_error = AICaptionGenerationError("safe provider failure")

        with self.assertRaisesRegex(AICaptionGenerationError, "safe provider failure"):
            self.generate()

        self.assertEqual(self.fake.deleted_names, ["files/test-image"])
        self.assertTrue(self.fake.uploaded_file_is_io_base)
        self.assertTrue(self.fake.uploaded_file_was_open_during_upload)
        self.assertTrue(self.fake.uploaded_file.closed)

    def test_upload_failure_closes_local_file_without_attempting_remote_delete(self):
        self.fake.upload_error = AICaptionGenerationError("upload failed")

        with self.assertRaisesRegex(AICaptionGenerationError, "upload failed"):
            self.generate()

        self.assertTrue(self.fake.uploaded_file_is_io_base)
        self.assertTrue(self.fake.uploaded_file_was_open_during_upload)
        self.assertTrue(self.fake.uploaded_file.closed)
        self.assertEqual(self.fake.deleted_names, [])

    @patch("apps.ai.gemini_service.GeminiClient")
    def test_service_closes_sdk_client_when_it_owns_the_client(self, client_class):
        client = FakeGeminiClient()
        client_class.return_value = client
        service = GeminiCaptionService(sleep=lambda _: None)

        service.generate(
            image_bytes=b"normalized-image-bytes",
            image_mime_type="image/jpeg",
            message="Describe the poster.",
            messages=[],
            hashtag_count=2,
        )

        client.close.assert_called_once_with()

    def test_cleanup_failure_does_not_mask_generation_failure(self):
        self.fake.generate_error = AICaptionGenerationError("original generation failure")
        self.fake.delete_error = AICaptionGenerationError("cleanup failure")

        with self.assertLogs("apps.ai.gemini_service", level="WARNING"):
            with self.assertRaisesRegex(
                AICaptionGenerationError, "original generation failure"
            ):
                self.generate()

        self.assertTrue(self.fake.uploaded_file.closed)

    def test_invalid_mime_type_is_rejected_before_client_or_upload_use(self):
        with self.assertRaisesRegex(AICaptionGenerationError, "format is not supported"):
            self.generate(image_mime_type="image/gif")
        self.assertIsNone(self.fake.uploaded_file)

    def test_invalid_hashtag_count_is_rejected_by_response_validation(self):
        self.fake.response = SimpleNamespace(text=valid_gemini_json(hashtag_count=1))

        with self.assertRaisesRegex(AICaptionGenerationError, "number of hashtags"):
            self.generate()

    @staticmethod
    def validate_hashtags(tags, *, expected_count=None):
        response = json.loads(valid_gemini_json(hashtag_count=len(tags)))
        response["hashtags"] = tags
        return GeminiCaptionService._validate_response(
            json.dumps(response),
            len(tags) if expected_count is None else expected_count,
        )

    def test_prefixed_bare_and_mixed_hashtags_are_normalized(self):
        prefixed = self.validate_hashtags(["#Weekend", "#Sale"])
        bare = self.validate_hashtags(["Weekend", "Sale"])
        mixed = self.validate_hashtags(["#Weekend", "Sale"])

        self.assertEqual(prefixed["hashtags"], ["#Weekend", "#Sale"])
        self.assertEqual(bare["hashtags"], ["#Weekend", "#Sale"])
        self.assertEqual(mixed["hashtags"], ["#Weekend", "#Sale"])

    def test_hashtag_count_is_checked_before_returning_normalized_values(self):
        with self.assertRaisesRegex(AICaptionGenerationError, "number of hashtags"):
            self.validate_hashtags(["Weekend"], expected_count=2)

    def test_invalid_hashtag_formats_are_rejected_without_repair(self):
        for tag in ("", " ", "two words", " #weekend", "#weekend ", "##weekend", "week#end"):
            with self.subTest(tag=tag):
                with self.assertRaisesRegex(AICaptionGenerationError, "invalid hashtags"):
                    self.validate_hashtags([tag])

    def test_case_insensitive_and_mixed_prefix_duplicates_are_rejected(self):
        for tags in (["#Weekend", "#weekend"], ["#Weekend", "Weekend"]):
            with self.subTest(tags=tags):
                with self.assertRaisesRegex(AICaptionGenerationError, "duplicate hashtags"):
                    self.validate_hashtags(tags)

    def test_hashtag_length_boundaries_are_preserved(self):
        maximum_content = "a" * 99
        accepted_prefixed = self.validate_hashtags([f"#{maximum_content}"])
        accepted_bare = self.validate_hashtags([maximum_content])
        self.assertEqual(len(accepted_prefixed["hashtags"][0]), 100)
        self.assertEqual(len(accepted_bare["hashtags"][0]), 100)

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid hashtags"):
            self.validate_hashtags(["a" * 100])
        with self.assertRaisesRegex(AICaptionGenerationError, "invalid hashtags"):
            self.validate_hashtags([f"#{'a' * 100}"])
