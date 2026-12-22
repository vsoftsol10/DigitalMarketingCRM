import logging
import json
import re
import secrets
import ssl
import time
from datetime import datetime, timezone as datetime_timezone
from typing import Any, Dict, Optional, Tuple, Union
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.utils import timezone

from .constants import (
    META_GRAPH_BASE_URL,
    META_HTTP_TIMEOUT_SECONDS,
    META_INSTAGRAM_PROFILE_FIELDS,
    META_PAGE_DETAIL_FIELDS,
    META_PAGE_FIELDS,
    META_TOKEN_URL,
)
from .exceptions import MetaAPIError
from apps.insights.sync_performance import (
    classify_provider_failure,
    emit_meta_request,
    request_operation,
)

logger = logging.getLogger(__name__)

META_PAGE_DISCOVERY_MAX_PAGES = 100


class _SizedStreamingBody:
    """Expose a bounded stream and known length to Requests without buffering."""

    _MAX_READ_SIZE = 64 * 1024

    def __init__(self, stream, size):
        self._stream = stream
        self._size = size
        self._position = 0

    def __len__(self):
        return self._size

    def tell(self):
        return self._position

    def read(self, amount=-1):
        remaining = self._size - self._position
        if remaining <= 0:
            return b""
        if amount is None or amount < 0:
            amount = self._MAX_READ_SIZE
        if amount == 0:
            return b""

        chunk = self._stream.read(min(amount, remaining))
        self._position += len(chunk)
        return chunk


class _StreamingMultipartBody:
    """Stream multipart fields and one known-length file without buffering."""

    _MAX_READ_SIZE = 64 * 1024

    def __init__(self, *, boundary, fields, fileobj, file_size):
        boundary_bytes = boundary.encode("ascii")
        segments = []
        for name, value in fields:
            segments.extend(
                (
                    b"--" + boundary_bytes + b"\r\n",
                    (
                        b'Content-Disposition: form-data; name="'
                        + name.encode("ascii")
                        + b'"\r\n\r\n'
                    ),
                    str(value).encode("utf-8"),
                    b"\r\n",
                )
            )
        segments.extend(
            (
                b"--" + boundary_bytes + b"\r\n",
                b'Content-Disposition: form-data; name="source"; '
                b'filename="facebook-optimized.jpg"\r\n',
                b"Content-Type: image/jpeg\r\n\r\n",
                ("file", fileobj, file_size),
                b"\r\n--" + boundary_bytes + b"--\r\n",
            )
        )
        self._segments = segments
        self._segment_index = 0
        self._segment_offset = 0
        self._file_bytes_read = 0
        self._file_size = file_size
        self._size = sum(
            segment[2] if isinstance(segment, tuple) else len(segment)
            for segment in segments
        )
        self._position = 0

    def __len__(self):
        return self._size

    def tell(self):
        return self._position

    def read(self, amount=-1):
        if amount is None or amount < 0:
            amount = self._MAX_READ_SIZE
        if amount == 0 or self._position >= self._size:
            return b""

        remaining = min(amount, self._MAX_READ_SIZE)
        output = bytearray()
        while remaining and self._segment_index < len(self._segments):
            segment = self._segments[self._segment_index]
            if isinstance(segment, tuple):
                _, fileobj, file_size = segment
                file_remaining = file_size - self._file_bytes_read
                if file_remaining <= 0:
                    self._segment_index += 1
                    self._segment_offset = 0
                    continue
                chunk = fileobj.read(min(remaining, file_remaining))
                if not chunk:
                    raise OSError("Multipart image stream ended before its declared size.")
                output.extend(chunk)
                self._file_bytes_read += len(chunk)
                consumed = len(chunk)
            else:
                segment_remaining = len(segment) - self._segment_offset
                if segment_remaining <= 0:
                    self._segment_index += 1
                    self._segment_offset = 0
                    continue
                consumed = min(remaining, segment_remaining)
                output.extend(
                    segment[
                        self._segment_offset : self._segment_offset + consumed
                    ]
                )
                self._segment_offset += consumed
            remaining -= consumed
            self._position += consumed
        return bytes(output)


class MetaAPIClient:
    """
    Small, provider-specific HTTP client for Meta Graph API.

    Responsibilities:
        - Build Graph API URLs.
        - Attach access tokens.
        - Exchange OAuth authorization codes.
        - Normalize Meta API errors.
        - Retrieve Pages and linked Instagram accounts.

    This class does not contain persistence logic.
    """

    _SAFE_META_ERROR_TYPES = {
        "OAuthException",
        "GraphMethodException",
        "FacebookApiException",
        "IGApiException",
        "Exception",
    }

    @staticmethod
    def _safe_upload_hostname(upload_url):
        """Return only a validated hostname, never URL credentials or query."""
        try:
            hostname = (urlsplit(upload_url).hostname or "").lower().rstrip(".")
        except (TypeError, ValueError):
            return "unknown"
        if (
            not hostname
            or len(hostname) > 253
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789.-:"
                for character in hostname
            )
        ):
            return "unknown"
        return hostname

    @staticmethod
    def _safe_ssl_failure_reason(error):
        """Classify SSL errors without logging their potentially sensitive text."""
        pending = [error]
        visited = set()
        while pending:
            current = pending.pop()
            if not isinstance(current, BaseException) or id(current) in visited:
                continue
            visited.add(id(current))

            if isinstance(current, ssl.SSLCertVerificationError):
                return "certificate_verification_failed"
            if getattr(current, "verify_code", None) is not None:
                return "certificate_verification_failed"

            reason = getattr(current, "reason", None)
            if isinstance(reason, str) and reason.upper() == "CERTIFICATE_VERIFY_FAILED":
                return "certificate_verification_failed"
            try:
                message = str(current)
            except Exception:
                message = ""
            if re.search(
                r"CERTIFICATE_VERIFY_FAILED|certificate verify failed",
                message,
                re.IGNORECASE,
            ):
                return "certificate_verification_failed"

            for nested in (
                getattr(current, "reason", None),
                getattr(current, "original_error", None),
                current.__cause__,
                current.__context__,
                *current.args,
            ):
                if isinstance(nested, BaseException):
                    pending.append(nested)

        return "ssl_transport_error"

    def __init__(self):
        self.base_url = META_GRAPH_BASE_URL

        self.timeout = getattr(
            settings,
            "META_HTTP_TIMEOUT_SECONDS",
            META_HTTP_TIMEOUT_SECONDS,
        )
        self.facebook_image_upload_timeout = (
            settings.FACEBOOK_IMAGE_UPLOAD_CONNECT_TIMEOUT_SECONDS,
            settings.FACEBOOK_IMAGE_UPLOAD_READ_TIMEOUT_SECONDS,
        )
        self.last_response_status_code = None

    # ========================================================
    # URL
    # ========================================================

    def _build_url(
        self,
        path: str,
    ) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path

        return f"{self.base_url}/" f"{path.lstrip('/')}"

    # ========================================================
    # ERROR HANDLING
    # ========================================================

    @staticmethod
    def _extract_error_message(
        payload: Any,
    ) -> str:
        if isinstance(payload, dict):
            error = payload.get("error")

            if isinstance(error, dict):
                message = error.get("message")

                if message:
                    return str(message)

            message = payload.get("message")

            if message:
                return str(message)

        return "Meta API request failed."

    @staticmethod
    def _safe_response(
        response: requests.Response,
        response_metadata: Optional[Dict[str, Any]] = None,
    ) -> dict:
        try:
            payload = response.json()

            if isinstance(payload, dict):
                if response_metadata is not None:
                    response_metadata["_provider_data_key_present"] = "data" in payload
                return payload

            if response_metadata is not None:
                response_metadata["_provider_data_key_present"] = False
                response_metadata["_unexpected_response_structure"] = True
            return {
                "data": payload,
            }

        except ValueError:
            if response_metadata is not None:
                response_metadata["_provider_data_key_present"] = False
                response_metadata["_unexpected_response_structure"] = True
            return {
                "error": {"message": (response.text or "Invalid response from Meta.")}
            }

    def _handle_response(
        self,
        response: requests.Response,
        response_metadata: Optional[Dict[str, Any]] = None,
    ) -> dict:
        payload = self._safe_response(response, response_metadata)

        if not response.ok:
            message = self._extract_error_message(
                payload,
            )

            raise MetaAPIError(
                message,
                status_code=response.status_code,
                error_payload=payload,
            )

        return payload

    @staticmethod
    def safe_error_metadata(error: MetaAPIError) -> dict:
        """Return only non-sensitive HTTP and Graph error identifiers."""
        payload = getattr(error, "error_payload", None)
        graph_error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(graph_error, dict):
            graph_error = {}

        def safe_integer(value):
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            return None

        return {
            "http_status": safe_integer(getattr(error, "status_code", None)),
            "graph_error_code": safe_integer(graph_error.get("code")),
            "graph_error_subcode": safe_integer(
                graph_error.get("error_subcode"),
            ),
        }

    # ========================================================
    # GET
    # ========================================================

    def get(
        self,
        path: str,
        *,
        access_token: str,
        params: Optional[Dict[str, Any]] = None,
        return_http_status: bool = False,
        response_metadata: Optional[Dict[str, Any]] = None,
    ) -> Union[dict, Tuple[dict, int]]:
        if not access_token:
            raise MetaAPIError(
                "Meta access token is required.",
            )

        request_params = dict(
            params or {},
        )

        request_params["access_token"] = access_token

        url = self._build_url(path)
        response = None
        request_started = time.monotonic()
        http_duration = 0.0
        failure_category = None
        try:
            try:
                try:
                    response = requests.get(
                        url,
                        params=request_params,
                        timeout=self.timeout,
                    )
                finally:
                    http_duration = time.monotonic() - request_started
            except requests.RequestException:
                # GET requests carry the access token in query parameters, and
                # logging request details or a traceback can expose that token.
                failure_category = "transport_error"
                logger.error("Meta GET request failed.")

                raise MetaAPIError(
                    "Meta API request failed.",
                ) from None

            payload = self._handle_response(
                response,
                response_metadata,
            )
            if return_http_status:
                return payload, response.status_code
            return payload
        except Exception as exc:
            failure_category = failure_category or classify_provider_failure(exc)
            raise
        finally:
            self.last_response_status_code = getattr(response, "status_code", None)
            emit_meta_request(
                provider="facebook",
                operation=request_operation(path, params, provider="facebook"),
                method="GET",
                duration_seconds=http_duration,
                response_status=self.last_response_status_code,
                failure_category=failure_category,
            )

    def post(self, path: str, *, access_token: str, data=None) -> dict:
        """POST to Graph without ever logging credentials or request bodies."""
        if not access_token:
            raise MetaAPIError("Meta access token is required.")

        payload = dict(data or {})
        payload["access_token"] = access_token
        url = self._build_url(path)
        self.last_response_status_code = None

        try:
            response = requests.post(url, data=payload, timeout=self.timeout)
            self.last_response_status_code = response.status_code
        except requests.Timeout as exc:
            logger.warning(
                "Meta POST request timed out. exception_type=%s",
                type(exc).__name__,
            )
            logger.error("Meta POST request failed.")
            raise MetaAPIError("Meta API request failed.") from None
        except requests.RequestException as exc:
            logger.warning(
                "Meta POST request raised a transport error. exception_type=%s",
                type(exc).__name__,
            )
            logger.error("Meta POST request failed.")
            raise MetaAPIError("Meta API request failed.") from None

        return self._handle_response(response)

    def upload_page_photo(
        self,
        page_id: str,
        *,
        access_token: str,
        caption: Optional[str] = None,
        image_file,
        file_size: int,
        published: Optional[bool] = None,
    ) -> dict:
        """Stream a JPEG to the Page Photos multipart endpoint."""
        if not page_id:
            raise MetaAPIError("Facebook Page ID is required for photo upload.")
        if not access_token:
            raise MetaAPIError("Meta access token is required.")
        if (
            not isinstance(file_size, int)
            or isinstance(file_size, bool)
            or file_size < 1
        ):
            raise MetaAPIError("A verified Facebook image size is required.")
        if not callable(getattr(image_file, "read", None)):
            raise MetaAPIError("A readable JPEG file is required for Facebook upload.")

        try:
            image_file.seek(0)
            image_file.seek(0, 2)
            actual_size = image_file.tell()
            image_file.seek(0)
        except (AttributeError, OSError, ValueError) as exc:
            raise MetaAPIError(
                "A seekable JPEG file is required for Facebook upload."
            ) from exc
        if actual_size != file_size:
            raise MetaAPIError(
                "The JPEG size does not match its verified metadata."
            )

        boundary = f"dmcrm-{secrets.token_hex(24)}"
        fields = []
        if caption is not None:
            fields.append(("caption", caption))
        if published is not None:
            fields.append(("published", "true" if published else "false"))
        fields.append(("access_token", access_token))
        body = _StreamingMultipartBody(
            boundary=boundary,
            fields=fields,
            fileobj=image_file,
            file_size=file_size,
        )
        url = self._build_url(f"/{page_id}/photos")
        self.last_response_status_code = None
        try:
            response = requests.post(
                url,
                data=body,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(len(body)),
                },
                timeout=self.facebook_image_upload_timeout,
            )
            self.last_response_status_code = response.status_code
        except requests.Timeout as exc:
            logger.warning(
                "Facebook Page photo upload timed out. exception_type=%s",
                type(exc).__name__,
            )
            raise MetaAPIError("Facebook Page photo upload failed.") from None
        except requests.RequestException as exc:
            logger.warning(
                "Facebook Page photo upload transport error. exception_type=%s",
                type(exc).__name__,
            )
            raise MetaAPIError("Facebook Page photo upload failed.") from None

        return self._handle_response(response)

    def upload_story_video(self, upload_url, *, access_token, video_file, file_size, offset):
        """Send the remaining Story bytes to the exact Meta-issued upload URL."""
        parsed = urlsplit(upload_url)
        if (
            parsed.scheme != "https" or parsed.hostname != "rupload.facebook.com"
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or not access_token or isinstance(offset, bool) or not isinstance(offset, int)
            or isinstance(file_size, bool) or not isinstance(file_size, int)
            or not 0 <= offset < file_size
        ):
            raise MetaAPIError("Invalid Facebook Story upload parameters.")
        upload_started = time.monotonic()
        try:
            response = requests.post(
                upload_url,
                data=_SizedStreamingBody(video_file, file_size - offset),
                headers={
                    "Authorization": f"OAuth {access_token}",
                    "offset": str(offset),
                    "file_size": str(file_size),
                    "Content-Length": str(file_size - offset),
                    "Content-Type": "application/octet-stream",
                },
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.exceptions.SSLError as exc:
            from .exceptions import MetaStoryTransferError
            reason = self._safe_ssl_failure_reason(exc)
            logger.warning(
                "Meta Story binary upload failed exception_type=%s reason=%s "
                "upload_host=rupload.facebook.com offset=%s file_size=%s duration_ms=%d",
                type(exc).__name__, reason, offset, file_size,
                int((time.monotonic() - upload_started) * 1000),
            )
            raise MetaStoryTransferError(reason) from None
        except requests.RequestException:
            from .exceptions import MetaStoryTransferError
            logger.warning(
                "Meta Story binary upload transport failure offset=%s file_size=%s duration_ms=%d",
                offset, file_size, int((time.monotonic() - upload_started) * 1000),
            )
            raise MetaStoryTransferError("transport_error") from None
        if 300 <= response.status_code < 400:
            raise MetaAPIError("Facebook Story upload redirect rejected.")
        return self._handle_response(response)

    def upload_reel_video(
        self,
        upload_url: str,
        *,
        access_token: str,
        video_file,
        file_size: int,
    ) -> dict:
        """Upload a Page Reel binary to Meta's resumable-upload URL."""
        if not upload_url:
            raise MetaAPIError("Facebook Reel upload URL is required.")
        if not access_token:
            raise MetaAPIError("Meta access token is required.")

        self.last_response_status_code = None
        request_started = time.monotonic()
        request_body = video_file
        if (
            callable(getattr(video_file, "read", None))
            and isinstance(file_size, int)
            and not isinstance(file_size, bool)
            and file_size > 0
        ):
            request_body = _SizedStreamingBody(video_file, file_size)
        try:
            response = requests.post(
                upload_url,
                data=request_body,
                headers={
                    "Authorization": f"OAuth {access_token}",
                    "offset": "0",
                    "file_size": str(file_size),
                    "Content-Length": str(file_size),
                    "Content-Type": "application/octet-stream",
                },
                timeout=self.timeout,
            )
            self.last_response_status_code = response.status_code
        except requests.exceptions.SSLError as exc:
            safe_file_size = (
                file_size
                if isinstance(file_size, int) and not isinstance(file_size, bool)
                else "unknown"
            )
            logger.warning(
                "Meta Reel binary upload SSL failure exception_type=%s reason=%s "
                "upload_host=%s during_binary_transfer=true file_size_bytes=%s "
                "duration_ms=%d",
                type(exc).__name__,
                self._safe_ssl_failure_reason(exc),
                self._safe_upload_hostname(upload_url),
                safe_file_size,
                int((time.monotonic() - request_started) * 1000),
            )
            raise MetaAPIError("Meta Reel video upload failed.") from None
        except requests.Timeout as exc:
            logger.warning(
                "Meta video upload timed out. exception_type=%s",
                type(exc).__name__,
            )
            logger.error("Meta Reel video upload failed.")
            raise MetaAPIError("Meta Reel video upload failed.") from None
        except requests.RequestException as exc:
            logger.warning(
                "Meta video upload raised a transport error. exception_type=%s",
                type(exc).__name__,
            )
            logger.error("Meta Reel video upload failed.")
            raise MetaAPIError("Meta Reel video upload failed.") from None

        return self._handle_response(response)

    # ========================================================
    # OAUTH CODE EXCHANGE
    # ========================================================

    def exchange_code_for_access_token(
        self,
        *,
        code: str,
        redirect_uri: Optional[str] = None,
    ) -> dict:
        if not code:
            raise MetaAPIError(
                "Meta authorization code is required.",
            )

        app_id = getattr(
            settings,
            "META_APP_ID",
            "",
        )

        app_secret = getattr(
            settings,
            "META_APP_SECRET",
            "",
        )

        redirect_uri = (
            redirect_uri
            or getattr(
                settings,
                "META_OAUTH_REDIRECT_URI",
                "",
            )
            or ""
        ).strip()

        if not app_id:
            raise MetaAPIError(
                "META_APP_ID is not configured.",
            )

        if not app_secret:
            raise MetaAPIError(
                "META_APP_SECRET is not configured.",
            )

        if not redirect_uri:
            raise MetaAPIError(
                "META_OAUTH_REDIRECT_URI is not configured.",
            )

        params = {
            "client_id": app_id,
            "client_secret": app_secret,
            "redirect_uri": redirect_uri,
            "code": code,
        }

        try:
            response = requests.get(
                META_TOKEN_URL,
                params=params,
                timeout=self.timeout,
            )

        except requests.RequestException:
            # The request URL contains the app secret and OAuth code. Do not
            # log the request exception or chain it into later traceback logs.
            logger.error("Meta OAuth token exchange request failed.")

            raise MetaAPIError(
                "Meta token exchange request failed.",
            ) from None

        return self._handle_response(
            response,
        )

    def exchange_user_access_token(
        self,
        *,
        access_token: str,
        required_permissions=("pages_show_list",),
        expected_user_id: Optional[str] = None,
    ) -> dict:
        """Exchange a Meta USER token without persisting or logging it.

        This method is intentionally isolated: OAuth callbacks, credential
        persistence, and lifecycle tasks do not invoke it. The returned token
        is available only to the caller in memory.
        """
        access_token = access_token.strip() if isinstance(access_token, str) else ""
        if not access_token:
            self._log_user_token_exchange_diagnostic(
                "exchange_preflight_failure",
                validation_reason="access_token_missing",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta USER access token is required for exchange.")

        if expected_user_id is not None and not str(expected_user_id).strip():
            self._log_user_token_exchange_diagnostic(
                "exchange_preflight_failure",
                validation_reason="expected_user_id_missing",
                level=logging.WARNING,
            )
            raise MetaAPIError("Expected Meta USER identity is required for exchange.")

        app_id = str(getattr(settings, "META_APP_ID", "") or "").strip()
        app_secret = str(getattr(settings, "META_APP_SECRET", "") or "").strip()
        if not app_id or not app_secret:
            self._log_user_token_exchange_diagnostic(
                "exchange_preflight_failure",
                validation_reason="meta_app_credentials_missing",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta app credentials are not configured.")

        params = {
            "client_id": app_id,
            "client_secret": app_secret,
            "grant_type": "fb_exchange_token",
            "fb_exchange_token": access_token,
        }
        try:
            response = requests.get(
                META_TOKEN_URL,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException:
            # The URL contains the source token and app secret. Never log or
            # chain the transport exception, which can include that URL.
            self._log_user_token_exchange_diagnostic(
                "http_transport_failure",
                level=logging.ERROR,
            )
            raise MetaAPIError("Meta USER token exchange request failed.") from None

        try:
            payload = response.json()
        except ValueError:
            payload = None
            self._log_user_token_exchange_diagnostic(
                "invalid_json_response",
                http_status=response.status_code,
            )

        if not response.ok:
            provider_error = payload.get("error") if isinstance(payload, dict) else {}
            if not isinstance(provider_error, dict):
                provider_error = {}
            safe_error = {}
            for key in ("code", "error_subcode"):
                value = provider_error.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    safe_error[key] = value
            error_payload = {"error": safe_error} if safe_error else {}
            self._log_user_token_exchange_diagnostic(
                "non_success_http_response",
                http_status=response.status_code,
                error_code=safe_error.get("code"),
                error_type=self._safe_meta_error_type(provider_error.get("type")),
                level=logging.WARNING,
            )
            raise MetaAPIError(
                "Meta USER token exchange failed.",
                status_code=response.status_code,
                error_payload=error_payload,
            )

        if not isinstance(payload, dict):
            self._log_user_token_exchange_diagnostic(
                "invalid_json_response",
                http_status=response.status_code,
                level=logging.WARNING,
            )
            raise MetaAPIError(
                "Meta USER token exchange returned an invalid response.",
                status_code=response.status_code,
            )

        exchanged_token = payload.get("access_token")
        if not isinstance(exchanged_token, str) or not exchanged_token.strip():
            self._log_user_token_exchange_diagnostic(
                "missing_access_token",
                http_status=response.status_code,
                level=logging.WARNING,
            )
            raise MetaAPIError(
                "Meta USER token exchange did not return an access token.",
                status_code=response.status_code,
            )
        exchanged_token = exchanged_token.strip()

        expires_in = None
        if "expires_in" in payload:
            expires_in_value = payload.get("expires_in")
            if isinstance(expires_in_value, bool):
                expires_in = None
            elif isinstance(expires_in_value, int):
                expires_in = expires_in_value
            elif (
                isinstance(expires_in_value, str)
                and expires_in_value.strip().isdigit()
            ):
                try:
                    expires_in = int(expires_in_value.strip())
                except ValueError:
                    expires_in = None
            if expires_in is None or expires_in <= 0:
                self._log_user_token_exchange_diagnostic(
                    "missing_or_invalid_expires_in",
                    http_status=response.status_code,
                    expires_in_present=True,
                    expires_in_type=self._safe_json_field_type(payload, "expires_in"),
                    token_type_present="token_type" in payload,
                    token_type_type=self._safe_json_field_type(payload, "token_type"),
                    level=logging.WARNING,
                )
                raise MetaAPIError(
                    "Meta USER token exchange returned an invalid expiry.",
                    status_code=response.status_code,
                )

        validated_metadata = self.validate_user_token_for_exchange(
            access_token=exchanged_token,
            required_permissions=required_permissions,
            expected_user_id=expected_user_id,
        )
        return {
            "access_token": exchanged_token,
            "expires_in": expires_in,
            **validated_metadata,
        }

    @staticmethod
    def _provider_timestamp(value: Any) -> Optional[int]:
        """Parse a non-negative provider Unix timestamp without coercion."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, str) and value.strip().isdigit():
            try:
                return int(value.strip())
            except ValueError:
                return None
        return None

    @staticmethod
    def _provider_datetime(timestamp: int) -> Optional[datetime]:
        try:
            return datetime.fromtimestamp(timestamp, tz=datetime_timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def _safe_meta_error_type(value: Any) -> Optional[str]:
        if isinstance(value, str) and value in MetaAPIClient._SAFE_META_ERROR_TYPES:
            return value
        return None

    @staticmethod
    def _safe_json_field_type(payload: dict, field: str) -> str:
        if field not in payload:
            return "missing"
        value = payload[field]
        if value is None:
            return "null"
        if isinstance(value, str):
            return "string"
        if isinstance(value, int) and not isinstance(value, bool):
            return "integer"
        return "other"

    @staticmethod
    def _log_user_token_exchange_diagnostic(
        failure_stage: str,
        *,
        http_status: Optional[int] = None,
        error_code: Optional[int] = None,
        error_type: Optional[str] = None,
        validation_reason: Optional[str] = None,
        expires_in_present: Optional[bool] = None,
        expires_in_type: Optional[str] = None,
        token_type_present: Optional[bool] = None,
        token_type_type: Optional[str] = None,
        level: int = logging.INFO,
    ) -> None:
        """Log allowlisted exchange diagnostics without request/provider data."""
        diagnostic = {"failure_stage": failure_stage}
        if isinstance(http_status, int) and not isinstance(http_status, bool):
            diagnostic["http_status_code"] = http_status
        if isinstance(error_code, int) and not isinstance(error_code, bool):
            diagnostic["meta_error_code"] = error_code
        if error_type:
            diagnostic["meta_error_type"] = error_type
        if validation_reason:
            diagnostic["validation_failure_reason"] = validation_reason
        if isinstance(expires_in_present, bool):
            diagnostic["expires_in_present"] = expires_in_present
        if expires_in_type in {"integer", "string", "null", "other", "missing"}:
            diagnostic["expires_in_type"] = expires_in_type
        if isinstance(token_type_present, bool):
            diagnostic["token_type_present"] = token_type_present
        if token_type_type in {"integer", "string", "null", "other", "missing"}:
            diagnostic["token_type_type"] = token_type_type
        logger.log(
            level,
            "Meta USER token exchange diagnostic: %s",
            json.dumps(diagnostic, separators=(",", ":"), sort_keys=True),
            extra={"meta_user_token_exchange": diagnostic},
        )

    def validate_user_token_for_exchange(
        self,
        *,
        access_token: str,
        required_permissions=("pages_show_list",),
        expected_user_id: Optional[str] = None,
    ) -> dict:
        """Validate a returned USER token and return safe expiry metadata."""
        app_id = str(getattr(settings, "META_APP_ID", "") or "").strip()
        if not app_id or not isinstance(access_token, str) or not access_token:
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_preflight_failure",
                validation_reason="app_id_or_access_token_missing_or_invalid",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta exchanged USER token validation failed.")
        if isinstance(required_permissions, str):
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_preflight_failure",
                validation_reason="required_permissions_invalid_type",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta exchanged USER token validation failed.")
        try:
            required = {
                permission.strip()
                for permission in required_permissions
                if isinstance(permission, str) and permission.strip()
            }
        except TypeError:
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_preflight_failure",
                validation_reason="required_permissions_not_iterable",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta exchanged USER token validation failed.") from None
        if not required:
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_preflight_failure",
                validation_reason="required_permissions_empty",
                level=logging.WARNING,
            )
            raise MetaAPIError("Meta exchanged USER token validation failed.")

        validation_reason = "debug_token_lookup_failed"
        try:
            debug = self.diagnose_token(access_token=access_token)
            if not isinstance(debug, dict):
                validation_reason = "debug_token_response_invalid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            debug_app_id = debug.get("app_id")
            token_type = debug.get("type")
            is_valid = debug.get("is_valid")
            expires_at = self._provider_timestamp(debug.get("expires_at"))
            data_access_expires_at = self._provider_timestamp(
                debug.get("data_access_expires_at")
            )

            if str(debug_app_id or "") != app_id:
                validation_reason = "app_id_mismatch"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            if not isinstance(token_type, str) or token_type.upper() != "USER":
                validation_reason = "token_type_not_user"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            if is_valid is not True:
                validation_reason = "token_not_valid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            if expected_user_id is not None:
                returned_user_id = debug.get("user_id")
                if (
                    not isinstance(returned_user_id, str)
                    or not returned_user_id.strip()
                    or returned_user_id.strip() != str(expected_user_id).strip()
                ):
                    validation_reason = "user_id_mismatch"
                    raise MetaAPIError("Meta exchanged USER token validation failed.")
            if expires_at is None:
                validation_reason = "token_expiry_missing_or_invalid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            if expires_at == 0:
                provider_expiry_state = "NO_FINITE_EXPIRY"
                provider_expires_at = None
            elif expires_at <= int(timezone.now().timestamp()):
                validation_reason = "token_expired"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            else:
                provider_expiry_state = "FINITE"
                provider_expires_at = self._provider_datetime(expires_at)
                if provider_expires_at is None:
                    validation_reason = "token_expiry_missing_or_invalid"
                    raise MetaAPIError("Meta exchanged USER token validation failed.")

            if data_access_expires_at is None:
                validation_reason = "data_access_expiry_missing_or_invalid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            if data_access_expires_at <= int(timezone.now().timestamp()):
                validation_reason = "data_access_expired"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            data_access_expiry = self._provider_datetime(data_access_expires_at)
            if data_access_expiry is None:
                validation_reason = "data_access_expiry_missing_or_invalid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")

            validation_reason = "permission_lookup_failed"
            permissions_response = self.get_user_permissions(
                access_token=access_token,
            )
            data = (
                permissions_response.get("data")
                if isinstance(permissions_response, dict)
                else None
            )
            if not isinstance(data, list):
                validation_reason = "permission_response_invalid"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            granted = {
                item.get("permission")
                for item in data
                if isinstance(item, dict)
                and item.get("status") == "granted"
                and isinstance(item.get("permission"), str)
            }
            if not required.issubset(granted):
                validation_reason = "required_permissions_missing"
                raise MetaAPIError("Meta exchanged USER token validation failed.")
            validated_metadata = {
                "provider_expiry_state": provider_expiry_state,
                "provider_expires_at": provider_expires_at,
                "data_access_expires_at": data_access_expiry,
            }
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_success",
                level=logging.INFO,
            )
            return validated_metadata
        except MetaAPIError as exc:
            # Do not pass through a provider payload or message that could
            # contain a token, secret, query string, or raw response data.
            details = self.safe_error_metadata(exc)
            provider_error = (
                exc.error_payload.get("error")
                if isinstance(exc.error_payload, dict)
                else None
            )
            if not isinstance(provider_error, dict):
                provider_error = {}
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_failure",
                http_status=details["http_status"],
                error_code=details["graph_error_code"],
                error_type=self._safe_meta_error_type(provider_error.get("type")),
                validation_reason=validation_reason,
                level=logging.WARNING,
            )
            safe_error = {
                key: value
                for key, value in (
                    ("code", details["graph_error_code"]),
                    ("error_subcode", details["graph_error_subcode"]),
                )
                if value is not None
            }
            raise MetaAPIError(
                "Meta exchanged USER token validation failed.",
                status_code=details["http_status"],
                error_payload={"error": safe_error} if safe_error else {},
            ) from None
        except Exception:
            self._log_user_token_exchange_diagnostic(
                "returned_token_validation_failure",
                validation_reason="unexpected_validation_error",
                level=logging.WARNING,
            )
            raise

    # ========================================================
    # CURRENT META USER
    # ========================================================

    def get_current_user(
        self,
        *,
        access_token: str,
    ) -> dict:
        return self.get(
            "/me",
            access_token=access_token,
            params={
                "fields": "id,name",
            },
        )

    # ========================================================
    # USER PERMISSIONS
    # ========================================================

    def get_user_permissions(
        self,
        *,
        access_token: str,
    ) -> dict:
        return self.get(
            "/me/permissions",
            access_token=access_token,
        )

    # ========================================================
    # DEBUG TOKEN
    # ========================================================

    def debug_token(
        self,
        *,
        input_token: str,
    ) -> dict:
        app_id = getattr(
            settings,
            "META_APP_ID",
            "",
        )

        app_secret = getattr(
            settings,
            "META_APP_SECRET",
            "",
        )

        if not app_id or not app_secret:
            raise MetaAPIError(
                "Meta app credentials are not configured.",
            )

        app_access_token = f"{app_id}|{app_secret}"

        return self.get(
            "/debug_token",
            access_token=app_access_token,
            params={
                "input_token": input_token,
            },
        )

    # ========================================================
    # FACEBOOK PAGES
    # ========================================================

    def get_pages(
        self,
        *,
        access_token: str,
        response_metadata: Optional[Dict[str, Any]] = None,
    ) -> list:
        discovered_pages = []
        cursor = None
        seen_cursors = set()
        first_response = None
        final_status = None
        total_count = 0
        paging_present = False
        paging_next_present = False
        data_present = True
        unexpected_response_structure = False

        try:
            for page_number in range(1, META_PAGE_DISCOVERY_MAX_PAGES + 1):
                page_metadata = {}
                params = {"fields": META_PAGE_FIELDS}
                if cursor:
                    params["after"] = cursor

                response, final_status = self.get(
                    "/me/accounts",
                    access_token=access_token,
                    params=params,
                    return_http_status=True,
                    response_metadata=page_metadata,
                )

                provider_data_key_present = page_metadata.pop(
                    "_provider_data_key_present",
                    "data" in response,
                )
                unexpected_response_structure = unexpected_response_structure or page_metadata.pop(
                    "_unexpected_response_structure",
                    False,
                )
                data_value = response.get("data")
                batch = data_value if provider_data_key_present else []
                paging = response.get("paging")
                current_paging_present = "paging" in response
                current_paging_valid = isinstance(paging, dict)
                has_next = bool(paging.get("next")) if current_paging_valid else False
                paging_present = paging_present or current_paging_present
                paging_next_present = paging_next_present or has_next
                data_present = data_present and bool(provider_data_key_present)

                if first_response is None:
                    first_response = {
                        "data_type": (
                            type(data_value).__name__
                            if provider_data_key_present
                            else "missing"
                        ),
                        "paging_present": current_paging_present,
                    }

                if not isinstance(batch, list) or (
                    current_paging_present and not current_paging_valid
                ):
                    unexpected_response_structure = True
                    if response_metadata is not None:
                        response_metadata.update(
                            {
                                "http_status_code": final_status,
                                "data_present": bool(provider_data_key_present),
                                "data_type": (
                                    type(data_value).__name__
                                    if provider_data_key_present
                                    else "missing"
                                ),
                                "parsed_page_count": (
                                    None if not isinstance(batch, list) else total_count
                                ),
                                "paging_present": paging_present,
                                "paging_next_present": paging_next_present,
                                "graph_error_code": None,
                                "graph_error_subcode": None,
                                "response_case": "unexpected_response_structure",
                            }
                        )
                    raise MetaAPIError("Meta returned an invalid Pages response.")

                discovered_pages.extend(batch)
                total_count += len(batch)

                if not has_next:
                    break

                cursors = paging.get("cursors")
                next_cursor = cursors.get("after") if isinstance(cursors, dict) else None
                if not isinstance(next_cursor, str) or not next_cursor:
                    raise MetaAPIError(
                        "Meta returned incomplete Facebook Page pagination data."
                    )
                if next_cursor in seen_cursors or next_cursor == cursor:
                    raise MetaAPIError("Meta returned a repeated Facebook Page cursor.")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise MetaAPIError(
                    "Facebook Page discovery exceeded the pagination limit."
                )

        except MetaAPIError as exc:
            if response_metadata is not None:
                error_metadata = self.safe_error_metadata(exc)
                response_metadata.update(
                    {
                        "http_status_code": error_metadata["http_status"],
                        "graph_error_code": error_metadata["graph_error_code"],
                        "graph_error_subcode": error_metadata["graph_error_subcode"],
                        "response_case": (
                            "unexpected_response_structure"
                            if unexpected_response_structure
                            else "api_request_failure"
                        ),
                    }
                )
            raise

        if response_metadata is not None:
            if unexpected_response_structure:
                response_case = "unexpected_response_structure"
            elif not data_present:
                response_case = "missing_data_key"
            elif not discovered_pages:
                response_case = "explicitly_empty_data"
            elif paging_next_present:
                response_case = "response_contains_additional_pages"
            else:
                response_case = "pages_returned"

            response_metadata.update(
                {
                    "http_status_code": final_status,
                    "data_present": data_present,
                    "data_type": first_response["data_type"] if first_response else "missing",
                    "parsed_page_count": total_count,
                    "paging_present": paging_present,
                    "paging_next_present": paging_next_present,
                    "response_case": response_case,
                    "graph_error_code": None,
                    "graph_error_subcode": None,
                }
            )

        return discovered_pages

    # ========================================================
    # SPECIFIC FACEBOOK PAGE
    # ========================================================

    def get_page(
        self,
        *,
        page_id: str,
        access_token: str,
    ) -> dict:
        if not page_id:
            raise MetaAPIError(
                "Facebook Page ID is required.",
            )

        return self.get(
            f"/{page_id}",
            access_token=access_token,
            params={
                "fields": META_PAGE_DETAIL_FIELDS,
            },
        )

    # ========================================================
    # INSTAGRAM PROFILE
    # ========================================================

    def get_instagram_profile(
        self,
        *,
        instagram_account_id: str,
        access_token: str,
    ) -> dict:
        if not instagram_account_id:
            raise MetaAPIError(
                "Instagram account ID is required.",
            )

        return self.get(
            f"/{instagram_account_id}",
            access_token=access_token,
            params={
                "fields": META_INSTAGRAM_PROFILE_FIELDS,
            },
        )

    # ========================================================
    # COMPATIBILITY ALIAS
    # ========================================================

    def get_assigned_pages(
        self,
        *,
        access_token: str,
    ) -> list:
        return self.get_pages(
            access_token=access_token,
        )

    # ========================================================
    # TOKEN DIAGNOSTICS
    # ========================================================

    def diagnose_token(
        self,
        *,
        access_token: str,
    ) -> dict:
        debug = self.debug_token(
            input_token=access_token,
        )

        return debug.get(
            "data",
            {},
        )
