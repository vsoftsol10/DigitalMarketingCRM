from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, override_settings

from .media_storage import (
    MediaStorageConfigurationError,
    MediaStorageError,
    ObjectMetadata,
)
from .media_storage.django_storage import R2DjangoStorage
from .media_storage.r2 import R2Configuration, R2MediaStorage


R2_SETTINGS = {
    "R2_ACCOUNT_ID": "account123",
    "R2_ACCESS_KEY_ID": "s3-access-key",
    "R2_SECRET_ACCESS_KEY": "s3-secret-key",
    "R2_BUCKET_NAME": "digital-marketing-crm-media",
    "R2_ENDPOINT_URL": "https://account123.r2.cloudflarestorage.com",
    "R2_REGION": "auto",
    "R2_PUBLIC_URL": "https://media.example.test",
}


@override_settings(**R2_SETTINGS)
class R2MediaStorageTests(SimpleTestCase):
    databases = set()

    def setUp(self):
        self.client = Mock()
        self.storage = R2MediaStorage(client=self.client)

    def test_configuration_requires_credentials_without_showing_values(self):
        with override_settings(R2_SECRET_ACCESS_KEY=""):
            with self.assertRaises(MediaStorageConfigurationError) as raised:
                R2Configuration.from_django_settings()

        self.assertIn("R2_SECRET_ACCESS_KEY", str(raised.exception))
        self.assertNotIn("s3-access-key", str(raised.exception))

    def test_configuration_rejects_non_https_or_mismatched_endpoint(self):
        with override_settings(R2_ENDPOINT_URL="http://attacker.invalid"):
            with self.assertRaises(MediaStorageConfigurationError):
                R2Configuration.from_django_settings()

        with override_settings(R2_REGION="us-east-1"):
            with self.assertRaisesRegex(MediaStorageConfigurationError, "'auto'"):
                R2Configuration.from_django_settings()

    def test_configuration_repr_does_not_include_s3_credentials(self):
        configuration = R2Configuration.from_django_settings()

        self.assertNotIn(R2_SETTINGS["R2_ACCESS_KEY_ID"], repr(configuration))
        self.assertNotIn(R2_SETTINGS["R2_SECRET_ACCESS_KEY"], repr(configuration))

    def test_boto_client_initializes_with_r2_s3_endpoint_and_auto_region(self):
        fake_boto3 = SimpleNamespace(client=Mock(return_value=self.client))
        with patch.dict("sys.modules", {"boto3": fake_boto3}):
            storage = R2MediaStorage()
            self.assertIs(storage.client, self.client)

        fake_boto3.client.assert_called_once_with(
            "s3",
            endpoint_url=R2_SETTINGS["R2_ENDPOINT_URL"],
            aws_access_key_id=R2_SETTINGS["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=R2_SETTINGS["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
        )

    def test_bucket_connectivity_check_uses_only_head_bucket(self):
        self.storage.check_bucket_access()

        self.client.head_bucket.assert_called_once_with(
            Bucket=R2_SETTINGS["R2_BUCKET_NAME"]
        )
        self.client.upload_fileobj.assert_not_called()
        self.client.delete_object.assert_not_called()

    def test_presigned_put_url_is_scoped_to_bucket_key_and_content_type(self):
        self.client.generate_presigned_url.return_value = "https://signed.example/put"

        result = self.storage.create_upload_url(
            "organizations/org-1/media/photo.jpg",
            content_type="image/jpeg",
            expires_in=600,
        )

        self.assertEqual(result, "https://signed.example/put")
        self.client.generate_presigned_url.assert_called_once_with(
            "put_object",
            Params={
                "Bucket": R2_SETTINGS["R2_BUCKET_NAME"],
                "Key": "organizations/org-1/media/photo.jpg",
                "ContentType": "image/jpeg",
            },
            ExpiresIn=600,
            HttpMethod="PUT",
        )

    def test_presigned_get_url_is_short_lived_and_scoped_to_the_bucket_key(self):
        self.client.generate_presigned_url.return_value = "https://signed.example/get"

        result = self.storage.create_download_url(
            "organizations/org-1/media/clip.mp4",
            expires_in=120,
        )

        self.assertEqual(result, "https://signed.example/get")
        self.client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={
                "Bucket": R2_SETTINGS["R2_BUCKET_NAME"],
                "Key": "organizations/org-1/media/clip.mp4",
            },
            ExpiresIn=120,
            HttpMethod="GET",
        )

    def test_presigned_get_url_expiration_is_bounded(self):
        with self.assertRaises(ValueError):
            self.storage.create_download_url(
                "organizations/org-1/media/clip.mp4",
                expires_in=601,
            )

    def test_generated_sigv4_url_signs_content_type_but_not_content_length(self):
        configuration = R2Configuration(
            account_id="account123",
            access_key_id="test-access-key",
            secret_access_key="test-secret-key",
            bucket_name=R2_SETTINGS["R2_BUCKET_NAME"],
            endpoint_url=R2_SETTINGS["R2_ENDPOINT_URL"],
            region="auto",
            public_url=R2_SETTINGS["R2_PUBLIC_URL"],
        )
        storage = R2MediaStorage(configuration=configuration)

        url = storage.create_upload_url(
            "organizations/org-1/media/photo.jpg",
            content_type="image/jpeg",
            expires_in=600,
        )

        query = parse_qs(urlsplit(url).query)
        signed_headers = query["X-Amz-SignedHeaders"][0].split(";")
        self.assertEqual(query["X-Amz-Algorithm"][0], "AWS4-HMAC-SHA256")
        credential_scope = query["X-Amz-Credential"][0].split("/", 1)[1]
        self.assertIn("/auto/s3/aws4_request", credential_scope)
        self.assertIn("content-type", signed_headers)
        self.assertIn("host", signed_headers)
        self.assertNotIn("content-length", signed_headers)

    def test_presigned_url_ttl_must_be_bounded(self):
        with self.assertRaises(ValueError):
            self.storage.create_upload_url(
                "org-1/photo.jpg",
                content_type="image/jpeg",
                expires_in=604801,
            )

    def test_upload_passes_content_type_metadata_and_cache_control(self):
        source = BytesIO(b"image-data")

        result = self.storage.upload_file(
            "org-1/photo.jpg",
            source,
            content_type="image/jpeg",
            metadata={"organization": "org-1"},
            cache_control="public, max-age=3600",
        )

        self.assertEqual(result, "org-1/photo.jpg")
        self.client.upload_fileobj.assert_called_once_with(
            Fileobj=source,
            Bucket=R2_SETTINGS["R2_BUCKET_NAME"],
            Key="org-1/photo.jpg",
            ExtraArgs={
                "ContentType": "image/jpeg",
                "Metadata": {"organization": "org-1"},
                "CacheControl": "public, max-age=3600",
            },
        )

    def test_exists_and_metadata_use_head_object(self):
        self.client.head_object.return_value = {
            "ContentLength": 9,
            "ContentType": "image/jpeg",
            "ETag": '"abc"',
            "Metadata": {"source": "upload"},
        }

        self.assertTrue(self.storage.exists("org-1/photo.jpg"))
        self.assertEqual(
            self.storage.get_metadata("org-1/photo.jpg"),
            ObjectMetadata(
                key="org-1/photo.jpg",
                size=9,
                content_type="image/jpeg",
                etag='"abc"',
                custom_metadata={"source": "upload"},
            ),
        )

    def test_exists_returns_false_for_not_found_and_raises_for_other_errors(self):
        not_found = Exception("not found")
        not_found.response = {
            "Error": {"Code": "404"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }
        self.client.head_object.side_effect = not_found
        self.assertFalse(self.storage.exists("missing.jpg"))

        denied = Exception("denied")
        denied.response = {"Error": {"Code": "AccessDenied"}}
        self.client.head_object.side_effect = denied
        with self.assertRaisesRegex(MediaStorageError, "AccessDenied"):
            self.storage.exists("private.jpg")

    def test_open_and_delete_use_object_operations(self):
        body = BytesIO(b"video-data")
        self.client.get_object.return_value = {
            "Body": body,
            "ContentLength": 10,
            "ContentType": "video/mp4",
        }

        reader = self.storage.open_file("org-1/clip.mp4")
        self.assertEqual(reader.size, 10)
        self.assertEqual(reader.content_type, "video/mp4")
        self.assertEqual(reader.stream.read(), b"video-data")
        reader.close()

        self.storage.delete("org-1/clip.mp4")
        self.client.delete_object.assert_called_once_with(
            Bucket=R2_SETTINGS["R2_BUCKET_NAME"],
            Key="org-1/clip.mp4",
        )

    def test_read_prefix_requests_only_a_bounded_byte_range(self):
        body = BytesIO(b"\xff\xd8\xff\xe0")
        self.client.get_object.return_value = {"Body": body}

        self.assertEqual(self.storage.read_prefix("org-1/photo.jpg", length=4), b"\xff\xd8\xff\xe0")
        self.client.get_object.assert_called_once_with(
            Bucket=R2_SETTINGS["R2_BUCKET_NAME"],
            Key="org-1/photo.jpg",
            Range="bytes=0-3",
        )
        self.assertTrue(body.closed)

    def test_public_url_encodes_key_and_requires_https_base(self):
        self.assertEqual(
            self.storage.public_url("org-1/café image.jpg"),
            "https://media.example.test/org-1/caf%C3%A9%20image.jpg",
        )
        self.assertEqual(
            self.storage.public_url("/org-1/image?draft#1.jpg"),
            "https://media.example.test//org-1/image%3Fdraft%231.jpg",
        )

        with override_settings(R2_PUBLIC_URL=""):
            storage = R2MediaStorage(client=self.client)
            with self.assertRaises(MediaStorageConfigurationError):
                storage.public_url("org-1/photo.jpg")

    def test_django_storage_adapter_preserves_file_storage_methods(self):
        backend = Mock()
        backend.upload_file.return_value = "org-1/photo.jpg"
        backend.public_url.return_value = (
            "https://media.example.test/org-1/photo.jpg"
        )
        backend.open_file.return_value = SimpleNamespace(
            stream=BytesIO(b"image-data"),
            size=10,
        )
        django_storage = R2DjangoStorage(backend=backend)
        content = ContentFile(b"image-data", name="photo.jpg")
        content.content_type = "image/jpeg"

        self.assertEqual(
            django_storage._save("org-1/photo.jpg", content),
            "org-1/photo.jpg",
        )
        backend.upload_file.assert_called_once()

        opened = django_storage._open("org-1/photo.jpg")
        self.assertEqual(opened.size, 10)
        self.assertEqual(opened.read(), b"image-data")
        self.assertEqual(
            django_storage.url("org-1/photo.jpg"),
            "https://media.example.test/org-1/photo.jpg",
        )
