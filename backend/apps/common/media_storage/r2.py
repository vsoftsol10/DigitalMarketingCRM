from dataclasses import dataclass, field
from typing import BinaryIO
from urllib.parse import parse_qsl, quote, urlsplit

from django.conf import settings

from .base import MediaStorageBackend, ObjectMetadata, ObjectReader
from .exceptions import MediaStorageConfigurationError, MediaStorageError


@dataclass(frozen=True)
class R2Configuration:
    account_id: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    bucket_name: str
    endpoint_url: str
    region: str
    public_url: str

    @classmethod
    def from_django_settings(cls):
        account_id = str(getattr(settings, "R2_ACCOUNT_ID", "") or "").strip()
        access_key_id = str(getattr(settings, "R2_ACCESS_KEY_ID", "") or "").strip()
        secret_access_key = str(
            getattr(settings, "R2_SECRET_ACCESS_KEY", "") or ""
        ).strip()
        bucket_name = str(getattr(settings, "R2_BUCKET_NAME", "") or "").strip()
        endpoint_url = str(getattr(settings, "R2_ENDPOINT_URL", "") or "").strip()
        region = str(getattr(settings, "R2_REGION", "auto") or "auto").strip()
        public_url = str(getattr(settings, "R2_PUBLIC_URL", "") or "").strip()

        missing = [
            name
            for name, value in (
                ("R2_ACCOUNT_ID", account_id),
                ("R2_ACCESS_KEY_ID", access_key_id),
                ("R2_SECRET_ACCESS_KEY", secret_access_key),
                ("R2_BUCKET_NAME", bucket_name),
            )
            if not value
        ]
        if missing:
            raise MediaStorageConfigurationError(
                "R2 configuration is incomplete; set: " + ", ".join(missing)
            )
        if any(character in account_id for character in "/\\:@"):
            raise MediaStorageConfigurationError("R2_ACCOUNT_ID is invalid.")
        if any(character in bucket_name for character in "/\\"):
            raise MediaStorageConfigurationError("R2_BUCKET_NAME is invalid.")

        expected_endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
        endpoint_url = endpoint_url or expected_endpoint
        endpoint = urlsplit(endpoint_url)
        if (
            endpoint.scheme != "https"
            or endpoint.netloc.lower() != f"{account_id}.r2.cloudflarestorage.com"
            or endpoint.path not in {"", "/"}
            or endpoint.query
            or endpoint.fragment
        ):
            raise MediaStorageConfigurationError(
                "R2_ENDPOINT_URL must be the HTTPS S3 endpoint for R2_ACCOUNT_ID."
            )
        if region != "auto":
            raise MediaStorageConfigurationError(
                "R2_REGION must be 'auto' for the R2 S3-compatible API."
            )
        if public_url:
            public_endpoint = urlsplit(public_url)
            if (
                public_endpoint.scheme != "https"
                or not public_endpoint.netloc
                or public_endpoint.username
                or public_endpoint.password
                or public_endpoint.query
                or public_endpoint.fragment
            ):
                raise MediaStorageConfigurationError(
                    "R2_PUBLIC_URL must be a public HTTPS base URL without credentials, query, or fragment."
                )

        return cls(
            account_id=account_id,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            bucket_name=bucket_name,
            endpoint_url=endpoint_url.rstrip("/"),
            region=region,
            public_url=public_url.rstrip("/"),
        )


class R2MediaStorage(MediaStorageBackend):
    """Cloudflare R2 adapter using its S3-compatible API via boto3."""

    def __init__(self, *, client=None, configuration=None):
        self.configuration = configuration or R2Configuration.from_django_settings()
        self._client = client

    @property
    def client(self):
        if self._client is None:
            try:
                import boto3
            except ImportError as exc:
                raise MediaStorageConfigurationError(
                    "R2 storage requires the boto3 dependency."
                ) from exc
            self._client = boto3.client(
                "s3",
                endpoint_url=self.configuration.endpoint_url,
                aws_access_key_id=self.configuration.access_key_id,
                aws_secret_access_key=self.configuration.secret_access_key,
                region_name=self.configuration.region,
            )
        return self._client

    @staticmethod
    def _validate_key(key):
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Object key must be a non-empty string.")

    def _bucket_call(self, operation, key, callback):
        self._validate_key(key)
        try:
            return callback()
        except Exception as exc:
            response = getattr(exc, "response", {}) or {}
            error_info = response.get("Error", {}) if isinstance(response, dict) else {}
            code = error_info.get("Code") if isinstance(error_info, dict) else None
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if operation == "check object" and (
                str(code) in {"404", "NoSuchKey", "NotFound"} or status == 404
            ):
                return None
            safe_code = str(code or type(exc).__name__)
            raise MediaStorageError(f"R2 {operation} failed ({safe_code}).") from exc

    def check_bucket_access(self):
        try:
            self.client.head_bucket(Bucket=self.configuration.bucket_name)
        except Exception as exc:
            response = getattr(exc, "response", {}) or {}
            error_info = response.get("Error", {}) if isinstance(response, dict) else {}
            code = error_info.get("Code") if isinstance(error_info, dict) else None
            raise MediaStorageError(
                f"R2 bucket access check failed ({str(code or type(exc).__name__)})."
            ) from exc

    def create_upload_url(self, key, *, content_type, expires_in):
        """Create a short-lived PUT URL scoped to one key and media type."""
        self._validate_key(key)
        if not content_type:
            raise ValueError("Content type is required to create an upload URL.")
        if not isinstance(expires_in, int) or not 1 <= expires_in <= 604800:
            raise ValueError("Presigned URL expiration must be between 1 and 604800 seconds.")
        try:
            return self.client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self.configuration.bucket_name,
                    "Key": key,
                    "ContentType": content_type,
                },
                ExpiresIn=expires_in,
                HttpMethod="PUT",
            )
        except Exception as exc:
            raise MediaStorageError(
                f"R2 upload URL generation failed ({type(exc).__name__})."
            ) from exc

    def create_sized_upload_url(self, key, *, content_type, content_length, expires_in):
        """Sign a PUT with an exact length for clients that send Content-Length."""
        self._validate_key(key)
        if not content_type or not isinstance(content_length, int) or content_length < 1:
            raise ValueError("Content type and a positive content length are required.")
        if not isinstance(expires_in, int) or not 1 <= expires_in <= 604800:
            raise ValueError("Presigned URL expiration must be between 1 and 604800 seconds.")
        try:
            url = self.client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self.configuration.bucket_name,
                    "Key": key,
                    "ContentType": content_type,
                    "ContentLength": content_length,
                },
                ExpiresIn=expires_in,
                HttpMethod="PUT",
            )
            signed = dict(parse_qsl(urlsplit(url).query)).get("X-Amz-SignedHeaders", "")
            if "content-length" not in signed.split(";"):
                raise MediaStorageError("R2 upload URL did not sign the content length.")
            return url
        except Exception as exc:
            raise MediaStorageError(
                f"R2 sized upload URL generation failed ({type(exc).__name__})."
            ) from exc

    def create_download_url(self, key, *, expires_in=120):
        """Create a short-lived private GET URL for backend media inspection."""
        self._validate_key(key)
        if not isinstance(expires_in, int) or not 1 <= expires_in <= 600:
            raise ValueError("Presigned download URL expiration must be between 1 and 600 seconds.")
        try:
            return self.client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.configuration.bucket_name,
                    "Key": key,
                },
                ExpiresIn=expires_in,
                HttpMethod="GET",
            )
        except Exception as exc:
            raise MediaStorageError(
                f"R2 download URL generation failed ({type(exc).__name__})."
            ) from exc

    def upload_file(
        self,
        key: str,
        fileobj: BinaryIO,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        cache_control: str | None = None,
    ) -> str:
        self._validate_key(key)
        extra_args = {}
        if content_type:
            extra_args["ContentType"] = content_type
        if metadata:
            extra_args["Metadata"] = metadata
        if cache_control:
            extra_args["CacheControl"] = cache_control
        self._bucket_call(
            "upload",
            key,
            lambda: self.client.upload_fileobj(
                Fileobj=fileobj,
                Bucket=self.configuration.bucket_name,
                Key=key,
                ExtraArgs=extra_args or None,
            ),
        )
        return key

    def exists(self, key: str) -> bool:
        response = self._bucket_call(
            "check object",
            key,
            lambda: self.client.head_object(
                Bucket=self.configuration.bucket_name,
                Key=key,
            ),
        )
        return response is not None

    def get_metadata(self, key: str) -> ObjectMetadata:
        response = self._bucket_call(
            "retrieve metadata",
            key,
            lambda: self.client.head_object(
                Bucket=self.configuration.bucket_name,
                Key=key,
            ),
        )
        if response is None:
            raise MediaStorageError("R2 object was not found.")
        return ObjectMetadata(
            key=key,
            size=int(response.get("ContentLength") or 0),
            content_type=response.get("ContentType"),
            etag=response.get("ETag"),
            last_modified=response.get("LastModified"),
            cache_control=response.get("CacheControl"),
            custom_metadata=response.get("Metadata") or {},
        )

    def delete(self, key: str) -> None:
        self._bucket_call(
            "delete",
            key,
            lambda: self.client.delete_object(
                Bucket=self.configuration.bucket_name,
                Key=key,
            ),
        )

    def public_url(self, key: str) -> str:
        self._validate_key(key)
        if not self.configuration.public_url:
            raise MediaStorageConfigurationError(
                "R2_PUBLIC_URL is required to generate public media URLs."
            )
        encoded_key = quote(key, safe="/-_.~")
        return f"{self.configuration.public_url}/{encoded_key}"

    def open_file(self, key: str, *, expected_etag=None, offset=0, expected_size=None) -> ObjectReader:
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("Object offset must be a nonnegative integer.")
        conditions = {}
        if expected_etag:
            conditions["IfMatch"] = expected_etag
        if offset:
            conditions["Range"] = f"bytes={offset}-"
        response = self._bucket_call(
            "read",
            key,
            lambda: self.client.get_object(
                Bucket=self.configuration.bucket_name,
                Key=key,
                **conditions,
            ),
        )
        if response is None:
            raise MediaStorageError("R2 object was not found.")
        if expected_etag and response.get("ETag") != expected_etag:
            response["Body"].close()
            raise MediaStorageError("R2 object identity changed.")
        if offset and (
            not isinstance(expected_size, int)
            or offset >= expected_size
            or response.get("ContentRange") != f"bytes {offset}-{expected_size - 1}/{expected_size}"
            or response.get("ContentLength") != expected_size - offset
        ):
            response["Body"].close()
            raise MediaStorageError("R2 object range was invalid.")
        return ObjectReader(
            stream=response["Body"],
            size=int(response.get("ContentLength") or 0),
            content_type=response.get("ContentType"),
        )

    def read_prefix(self, key: str, length: int = 16, *, expected_etag=None) -> bytes:
        """Read only the first bytes needed to validate a media signature."""
        self._validate_key(key)
        if not isinstance(length, int) or length < 1 or length > 4096:
            raise ValueError("Prefix length must be between 1 and 4096 bytes.")
        response = self._bucket_call(
            "read object header",
            key,
            lambda: self.client.get_object(
                Bucket=self.configuration.bucket_name,
                Key=key,
                Range=f"bytes=0-{length - 1}",
                **({"IfMatch": expected_etag} if expected_etag else {}),
            ),
        )
        if response is None:
            raise MediaStorageError("R2 object was not found.")
        body = response["Body"]
        try:
            return body.read(length)
        finally:
            body.close()


class PinnedR2VideoStorage:
    """Read one verified object identity throughout video inspection."""

    def __init__(self, storage, etag, size):
        if not isinstance(etag, str) or not etag.strip() or etag.startswith("W/"):
            raise MediaStorageError("A strong R2 object validator is required.")
        self.storage = storage
        self.etag = etag
        self.size = size

    def read_prefix(self, key, length=16):
        return self.storage.read_prefix(key, length, expected_etag=self.etag)

    def open_file(self, key):
        return self.storage.open_file(key, expected_etag=self.etag)

    def create_download_url(self, key, *, expires_in):
        return self.storage.create_download_url(key, expires_in=expires_in)
