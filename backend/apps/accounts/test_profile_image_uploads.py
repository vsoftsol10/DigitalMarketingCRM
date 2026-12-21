from datetime import timedelta
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.db import OperationalError, close_old_connections, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import ProfileImageUploadSession, User
from apps.accounts.management.commands.audit_profile_image_staging import is_legacy_staging_reference
from apps.accounts.profile_image_processing import read_verified_profile_image
from apps.accounts.profile_image_storage import profile_staging_storage
from apps.accounts.profile_image_upload_views import (
    ProfileImageCompleteThrottle, ProfileImageCreateThrottle,
    ProfileImageUploadSessionCompleteAPIView, ProfileImageUploadSessionCreateAPIView,
)
from apps.accounts.serializers import ProfileImageUploadInvalid
from apps.common.exception_handler import custom_exception_handler
from apps.common.media_storage.base import ObjectMetadata, ObjectReader
from apps.common.media_storage.exceptions import MediaStorageConfigurationError
from apps.common.media_storage.r2 import R2Configuration, R2MediaStorage
from rest_framework.exceptions import ValidationError


class ProfileImageR2UploadTests(TestCase):
    create_url = "/api/auth/me/profile-image-upload-sessions/"

    def setUp(self):
        self.user = User.objects.create_user(
            email="profile-r2@example.com",
            first_name="Profile",
            password="password",
        )
        self.other_user = User.objects.create_user(
            email="profile-r2-other@example.com",
            first_name="Other",
            password="password",
        )
        self.client = APIClient(secure=True)
        self.client.force_authenticate(self.user)
        throttle = patch("apps.common.throttles.RedisRateThrottle.allow_request", return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)
        staging = patch("apps.accounts.profile_image_upload_views.profile_staging_storage")
        self.staging_storage = staging.start()
        self.addCleanup(staging.stop)
        output = BytesIO()
        Image.new("RGB", (4, 3), color=(10, 20, 30)).save(output, format="JPEG")
        self.image_bytes = output.getvalue()

    def create_session(self, storage_class, *, filename="avatar.jpg", content_type="image/jpeg"):
        storage = storage_class.return_value
        self.staging_storage.return_value = storage
        storage.create_sized_upload_url.return_value = "https://signed-r2.example/put"
        response = self.client.post(
            self.create_url,
            {
                "filename": filename,
                "content_type": content_type,
                "file_size": len(self.image_bytes),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        return response.data["data"], storage

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_authenticated_user_gets_user_scoped_presigned_upload(self, storage_class):
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])

        self.assertEqual(session.user, self.user)
        self.assertTrue(session.object_key.startswith(f"users/{self.user.pk}/profile/uploads/"))
        self.assertEqual(data["method"], "PUT")
        self.assertEqual(data["headers"], {"Content-Type": "image/jpeg"})
        self.assertNotIn("object_key", data)
        storage.create_sized_upload_url.assert_called_once_with(
            session.object_key,
            content_type="image/jpeg",
            content_length=len(self.image_bytes),
            expires_in=settings.R2_UPLOAD_URL_TTL_SECONDS,
        )

    @patch("apps.accounts.serializers.R2MediaStorage")
    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_completion_verifies_r2_object_and_profile_update_attaches_it(
        self, storage_class, serializer_storage_class
    ):
        self.user.profile_image = "users/profile/legacy-avatar.jpg"
        self.user.save(update_fields=["profile_image"])
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=len(self.image_bytes),
            content_type="image/jpeg",
        )
        storage.open_file.return_value = ObjectReader(
            BytesIO(self.image_bytes),
            size=len(self.image_bytes),
            content_type="image/jpeg",
        )
        serializer_storage_class.return_value.public_url.side_effect = (
            lambda key: f"https://media.example/{key}"
        )

        complete_url = f"{self.create_url}{session.id}/complete/"
        completed = self.client.post(complete_url, {}, format="json")

        self.assertEqual(completed.status_code, 200)
        self.assertEqual(completed.data["data"]["status"], "COMPLETED")
        session.refresh_from_db()
        self.assertEqual(session.actual_size, len(self.image_bytes))

        updated = self.client.patch(
            "/api/auth/me/",
            {
                "first_name": "New Name",
                "last_name": "User",
                "phone": "555-0100",
                "profile_image_upload_id": str(session.id),
            },
            format="json",
        )

        self.assertEqual(updated.status_code, 200)
        session.refresh_from_db()
        self.assertNotEqual(session.final_object_key, session.object_key)
        self.assertTrue(session.final_object_key.startswith(f"users/{self.user.pk}/profile/final/"))
        self.assertEqual(
            updated.data["data"]["profile_image"],
            f"https://media.example/{session.final_object_key}",
        )
        serializer_storage_class.return_value.public_url.assert_called_with(session.final_object_key)
        self.user.refresh_from_db()
        self.assertEqual(session.attached_at is not None, True)
        self.assertEqual(self.user.profile_image_r2_key, session.final_object_key)
        self.assertEqual(self.user.profile_image.name, "users/profile/legacy-avatar.jpg")

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_completion_is_idempotent_after_verification(self, storage_class):
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        session.status = ProfileImageUploadSession.Status.COMPLETED
        session.final_object_key = "users/example/profile/final/avatar.jpg"
        session.actual_size = session.expected_size
        session.completed_at = timezone.now()
        session.save(update_fields=["status", "final_object_key", "actual_size", "completed_at"])

        response = self.client.post(f"{self.create_url}{session.id}/complete/", {}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["status"], "COMPLETED")
        storage_class.assert_not_called()

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_overwriting_upload_key_cannot_change_final_image(self, storage_class):
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        objects = {session.object_key: self.image_bytes}

        def metadata(key):
            return ObjectMetadata(key=key, size=len(objects[key]), content_type="image/jpeg")

        def open_file(key):
            return ObjectReader(BytesIO(objects[key]), len(objects[key]), "image/jpeg")

        def upload_file(key, stream, *, content_type):
            self.assertEqual(content_type, "image/jpeg")
            objects[key] = stream.read()

        storage.get_metadata.side_effect = metadata
        storage.open_file.side_effect = open_file
        storage.upload_file.side_effect = upload_file
        url = f"{self.create_url}{session.id}/complete/"
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 200)
        session.refresh_from_db()
        final_key = session.final_object_key
        finalized_bytes = objects[final_key]
        self.assertNotEqual(final_key, session.object_key)
        objects[session.object_key] = b"replacement from old PUT"
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 200)
        self.assertEqual(objects[final_key], finalized_bytes)
        with Image.open(BytesIO(finalized_bytes)) as image:
            image.load()
        storage.upload_file.assert_called_once()
        self.assertEqual(storage.open_file.call_count, 1)

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_legacy_completed_session_cannot_attach_without_final_key(self, storage_class):
        data, _storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        session.status = ProfileImageUploadSession.Status.COMPLETED
        session.save(update_fields=["status"])
        response = self.client.patch(
            "/api/auth/me/", {"profile_image_upload_id": str(session.id)}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "profile_image_upload_invalid")
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image_r2_key, "")

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_foreign_user_cannot_complete_or_attach_an_upload(self, storage_class):
        data, _storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        session.status = ProfileImageUploadSession.Status.COMPLETED
        session.final_object_key = "users/example/profile/final/avatar.jpg"
        session.save(update_fields=["status", "final_object_key"])

        self.client.force_authenticate(self.other_user)
        complete = self.client.post(f"{self.create_url}{session.id}/complete/", {}, format="json")
        attach = self.client.patch(
            "/api/auth/me/",
            {"profile_image_upload_id": str(session.id)},
            format="json",
        )

        self.assertEqual(complete.status_code, 404)
        self.assertEqual(attach.status_code, 400)
        self.other_user.refresh_from_db()
        self.assertEqual(self.other_user.profile_image_r2_key, "")

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_invalid_type_extension_and_oversized_image_are_rejected(self, storage_class):
        cases = (
            ("avatar.gif", "image/gif", 100),
            ("avatar.png", "image/jpeg", 100),
            ("avatar.jpg", "image/jpeg", 5 * 1024 * 1024 + 1),
        )
        for filename, content_type, size in cases:
            with self.subTest(filename=filename, content_type=content_type, size=size):
                response = self.client.post(
                    self.create_url,
                    {"filename": filename, "content_type": content_type, "file_size": size},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
        storage_class.assert_not_called()
        self.assertFalse(ProfileImageUploadSession.objects.exists())

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_size_mismatch_and_invalid_image_content_do_not_complete(self, storage_class):
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=session.expected_size + 1,
            content_type=session.content_type,
        )
        response = self.client.post(f"{self.create_url}{session.id}/complete/", {}, format="json")
        self.assertEqual(response.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, ProfileImageUploadSession.Status.FAILED)

        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=session.expected_size,
            content_type=session.content_type,
        )
        storage.open_file.return_value = ObjectReader(
            BytesIO(b"x" * session.expected_size),
            size=session.expected_size,
            content_type=session.content_type,
        )
        invalid = self.client.post(
            f"{self.create_url}{session.id}/complete/",
            {},
            format="json",
        )
        self.assertEqual(invalid.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, ProfileImageUploadSession.Status.FAILED)

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_expired_session_cannot_be_verified_or_attached(self, storage_class):
        data, storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=["expires_at"])

        response = self.client.post(f"{self.create_url}{session.id}/complete/", {}, format="json")

        self.assertEqual(response.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, ProfileImageUploadSession.Status.EXPIRED)
        storage_class.assert_not_called()

    @patch("apps.accounts.profile_image_upload_views.R2MediaStorage")
    def test_expired_completed_session_returns_recoverable_error(self, storage_class):
        data, _storage = self.create_session(storage_class)
        session = ProfileImageUploadSession.objects.get(id=data["upload_id"])
        session.status = ProfileImageUploadSession.Status.COMPLETED
        session.final_object_key = "users/example/profile/final/avatar.jpg"
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=["status", "final_object_key", "expires_at"])
        response = self.client.patch(
            "/api/auth/me/", {"profile_image_upload_id": str(session.id)}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "profile_image_upload_invalid")
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image_r2_key, "")

    def test_legacy_cloudinary_profile_image_remains_in_response(self):
        self.user.profile_image = "users/profile/legacy-avatar.jpg"
        self.user.save(update_fields=["profile_image"])
        with patch.object(
            self.user.profile_image.storage,
            "url",
            return_value="https://res.cloudinary.com/example/image/upload/legacy-avatar.jpg",
        ):
            response = self.client.get("/api/auth/me/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["data"]["profile_image"],
            "https://res.cloudinary.com/example/image/upload/legacy-avatar.jpg",
        )

    def test_profile_api_rejects_legacy_multipart_image_writes(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        response = self.client.patch(
            "/api/auth/me/",
            {"profile_image": SimpleUploadedFile("avatar.jpg", self.image_bytes, "image/jpeg")},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image.name)


class ProfileImageValidationTests(SimpleTestCase):
    def test_reencoding_removes_exif_and_appended_bytes_and_applies_orientation(self):
        output = BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private description"
        Image.new("RGB", (12, 8)).save(output, format="JPEG", exif=exif)
        data = output.getvalue() + b"UNTRUSTED_APPENDED_PAYLOAD"
        session = SimpleNamespace(object_key="staging", expected_size=len(data), content_type="image/jpeg")
        storage = SimpleNamespace(
            get_metadata=lambda key: ObjectMetadata(key, len(data), "image/jpeg"),
            open_file=lambda key: ObjectReader(BytesIO(data), len(data), "image/jpeg"),
        )
        with read_verified_profile_image(storage, session) as sanitized:
            encoded = sanitized.read()
            self.assertNotIn(b"UNTRUSTED_APPENDED_PAYLOAD", encoded)
            with Image.open(BytesIO(encoded)) as image:
                self.assertEqual(image.size, (8, 12))
                self.assertFalse(image.getexif())

    def test_legacy_reference_detection(self):
        self.assertTrue(is_legacy_staging_reference("users/id/profile/abc.jpg"))
        self.assertTrue(is_legacy_staging_reference("users/id/profile/uploads/abc.jpg"))
        self.assertFalse(is_legacy_staging_reference("users/id/profile/final/abc.jpg"))
        self.assertFalse(is_legacy_staging_reference("organizations/id/media/abc.jpg"))

    @override_settings(
        R2_PROFILE_STAGING_BUCKET_NAME="private-staging",
        R2_PROFILE_STAGING_ACCESS_KEY_ID="test", R2_PROFILE_STAGING_SECRET_ACCESS_KEY="test",
    )
    @patch("apps.accounts.profile_image_storage.R2Configuration.from_django_settings")
    def test_staging_uses_separate_bucket_without_public_url(self, configuration):
        configuration.return_value = R2Configuration(
            "account", "public-key", "public-secret", "public-bucket",
            "https://example.r2.cloudflarestorage.com", "auto", "https://media.example",
        )
        storage = profile_staging_storage()
        self.assertEqual(storage.configuration.bucket_name, "private-staging")
        self.assertEqual(storage.configuration.public_url, "")
        with override_settings(R2_PROFILE_STAGING_BUCKET_NAME="public-bucket"):
            with self.assertRaises(MediaStorageConfigurationError):
                profile_staging_storage()

    def test_valid_images_are_reencoded(self):
        for image_format, content_type in (
            ("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp"),
        ):
            with self.subTest(image_format=image_format):
                output = BytesIO()
                Image.new("RGB", (8, 8)).save(output, format=image_format)
                data = output.getvalue()
                session = SimpleNamespace(
                    object_key="staging", expected_size=len(data), content_type=content_type,
                )
                storage = SimpleNamespace(
                    get_metadata=lambda key: ObjectMetadata(key, len(data), content_type),
                    open_file=lambda key: ObjectReader(BytesIO(data), len(data), content_type),
                )
                with read_verified_profile_image(storage, session) as verified:
                    with Image.open(verified) as image:
                        self.assertEqual(image.format, image_format)
                        self.assertEqual(image.size, (8, 8))

    def test_presigned_profile_upload_signs_exact_length(self):
        import boto3

        client = boto3.client(
            "s3", endpoint_url="https://example.r2.cloudflarestorage.com",
            region_name="auto", aws_access_key_id="test", aws_secret_access_key="test",
        )
        storage = R2MediaStorage(client=client, configuration=SimpleNamespace(bucket_name="test-bucket"))
        url = storage.create_sized_upload_url(
            "users/test/profile/uploads/avatar.jpg",
            content_type="image/jpeg", content_length=123, expires_in=600,
        )
        headers = parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"][0].split(";")
        self.assertIn("content-length", headers)
        self.assertIn("content-type", headers)
        self.assertTrue(urlsplit(url).path.endswith("/users/test/profile/uploads/avatar.jpg"))

    def test_invalid_session_error_has_a_safe_machine_readable_code(self):
        response = custom_exception_handler(ProfileImageUploadInvalid(), {})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "profile_image_upload_invalid")

    def test_full_decode_rejects_truncated_jpeg(self):
        output = BytesIO()
        Image.new("RGB", (32, 32)).save(output, format="JPEG")
        truncated = output.getvalue()[:-10]
        session = SimpleNamespace(object_key="staging", expected_size=len(truncated), content_type="image/jpeg")
        storage = SimpleNamespace(
            get_metadata=lambda key: ObjectMetadata(key, len(truncated), "image/jpeg"),
            open_file=lambda key: ObjectReader(BytesIO(truncated), len(truncated), "image/jpeg"),
        )
        with self.assertRaises(ValidationError):
            read_verified_profile_image(storage, session)

    def test_decoded_pixel_budget_is_enforced(self):
        output = BytesIO()
        Image.new("RGB", (8, 8)).save(output, format="PNG")
        data = output.getvalue()
        session = SimpleNamespace(object_key="staging", expected_size=len(data), content_type="image/png")
        storage = SimpleNamespace(
            get_metadata=lambda key: ObjectMetadata(key, len(data), "image/png"),
            open_file=lambda key: ObjectReader(BytesIO(data), len(data), "image/png"),
        )
        with patch("apps.accounts.profile_image_processing.MAX_DECODED_PIXELS", 32):
            with self.assertRaises(ValidationError):
                read_verified_profile_image(storage, session)

    def test_decompression_bomb_warning_is_rejected(self):
        output = BytesIO()
        Image.new("RGB", (8, 8)).save(output, format="PNG")
        data = output.getvalue()
        session = SimpleNamespace(object_key="staging", expected_size=len(data), content_type="image/png")
        storage = SimpleNamespace(
            get_metadata=lambda key: ObjectMetadata(key, len(data), "image/png"),
            open_file=lambda key: ObjectReader(BytesIO(data), len(data), "image/png"),
        )
        with patch("PIL.Image.MAX_IMAGE_PIXELS", 40):
            with self.assertRaises(ValidationError):
                read_verified_profile_image(storage, session)


class ProfileImageThrottleTests(SimpleTestCase):
    @override_settings(DMC_RATE_LIMITS={
        "profile_image_upload_create": ((1, 60),),
        "profile_image_upload_complete": ((1, 60),),
    }, DMC_RATE_LIMIT_REDIS_FAILURE_POLICY="closed")
    def test_limits_are_independent_per_user_and_return_429(self):
        counts = {}

        def evaluate(script, number, *args):
            result = []
            for key in args[:number]:
                counts[key] = counts.get(key, 0) + 1
                result.extend([counts[key], 60000])
            return result

        redis = SimpleNamespace(eval=evaluate)
        factory = APIRequestFactory()
        user = SimpleNamespace(pk="user-one", is_authenticated=True)
        other = SimpleNamespace(pk="user-two", is_authenticated=True)
        session = SimpleNamespace(id="00000000-0000-0000-0000-000000000001",
                                  status="COMPLETED", actual_size=10)

        def request(view, actor, **kwargs):
            req = factory.post("/", {}, format="json")
            force_authenticate(req, user=actor)
            return view(req, **kwargs)

        with patch("apps.common.throttles.RedisRateThrottle._redis_client", return_value=redis):
            create = ProfileImageUploadSessionCreateAPIView.as_view()
            complete = ProfileImageUploadSessionCompleteAPIView.as_view()
            self.assertEqual(request(create, user).status_code, 400)
            limited = request(create, user)
            self.assertEqual(limited.status_code, 429)
            self.assertIn("Retry-After", limited)
            self.assertEqual(request(create, other).status_code, 400)
            with patch("apps.accounts.profile_image_upload_views.claim_profile_upload",
                       return_value=(session, None)):
                self.assertEqual(request(complete, user, upload_id=session.id).status_code, 200)
                self.assertEqual(request(complete, user, upload_id=session.id).status_code, 429)


@skipUnless(connection.vendor == "postgresql", "Row locking requires PostgreSQL")
class ProfileImageConcurrentUpdateTests(TransactionTestCase):
    def create_private_session(self):
        user = User.objects.create_user(email="completion-profile@example.com", first_name="Profile")
        session = ProfileImageUploadSession.objects.create(
            user=user, object_key="users/test/profile/uploads/avatar.jpg",
            original_filename="avatar.jpg", content_type="image/jpeg",
            expected_size=10, staging_is_private=True,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return user, session

    def test_duplicate_completion_does_not_process_under_a_database_lock(self):
        user, session = self.create_private_session()
        started, resume = Event(), Event()
        url = f"/api/auth/me/profile-image-upload-sessions/{session.id}/complete/"

        def read_image(storage, claimed):
            self.assertFalse(connection.in_atomic_block)
            started.set()
            if not resume.wait(timeout=10):
                raise RuntimeError("Test timed out")
            return BytesIO(b"sanitized")

        def complete():
            close_old_connections()
            try:
                client = APIClient(secure=True)
                client.force_authenticate(user)
                return client.post(url, {}, format="json").status_code
            finally:
                connections.close_all()

        with patch("apps.common.throttles.RedisRateThrottle.allow_request", return_value=True), \
             patch("apps.accounts.profile_image_upload_views.profile_staging_storage"), \
             patch("apps.accounts.profile_image_upload_views.read_verified_profile_image", side_effect=read_image), \
             patch("apps.accounts.profile_image_upload_views.R2MediaStorage") as final_storage:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(complete)
                try:
                    self.assertTrue(started.wait(timeout=10))
                    client = APIClient(secure=True)
                    client.force_authenticate(user)
                    self.assertEqual(client.post(url, {}, format="json").status_code, 409)
                finally:
                    resume.set()
                self.assertEqual(future.result(timeout=10), 200)
            final_storage.return_value.upload_file.assert_called_once()

    def test_database_failure_after_upload_recovers_with_a_new_fenced_key(self):
        user, session = self.create_private_session()
        client = APIClient(secure=True)
        client.force_authenticate(user)
        url = f"/api/auth/me/profile-image-upload-sessions/{session.id}/complete/"
        with patch("apps.common.throttles.RedisRateThrottle.allow_request", return_value=True), \
             patch("apps.accounts.profile_image_upload_views.profile_staging_storage"), \
             patch("apps.accounts.profile_image_upload_views.read_verified_profile_image",
                   side_effect=lambda *args: BytesIO(b"sanitized")), \
             patch("apps.accounts.profile_image_upload_views.R2MediaStorage") as final_storage:
            with patch("apps.accounts.profile_image_upload_views.finish_profile_upload",
                       side_effect=OperationalError("simulated database failure")):
                self.assertEqual(client.post(url, {}, format="json").status_code, 500)
            session.refresh_from_db()
            first_key = final_storage.return_value.upload_file.call_args.args[0]
            self.assertEqual(session.status, ProfileImageUploadSession.Status.PROCESSING)
            self.assertEqual(session.final_object_key, "")
            session.processing_lease_expires_at = timezone.now() - timedelta(seconds=1)
            session.save(update_fields=["processing_lease_expires_at"])
            self.assertEqual(client.post(url, {}, format="json").status_code, 200)
            session.refresh_from_db()
            self.assertNotEqual(session.final_object_key, first_key)
            user.refresh_from_db()
            self.assertEqual(user.profile_image_r2_key, "")

    def test_concurrent_profile_updates_preserve_both_changes(self):
        user = User.objects.create_user(email="concurrent-profile@example.com", first_name="Initial")
        sessions = [
            ProfileImageUploadSession.objects.create(
                user=user, object_key=f"uploads/{index}", final_object_key=f"final/{index}",
                original_filename="avatar.jpg", content_type="image/jpeg", expected_size=10,
                actual_size=10, status=ProfileImageUploadSession.Status.COMPLETED,
                expires_at=timezone.now() + timedelta(hours=1),
            )
            for index in range(2)
        ]
        barrier = Barrier(2)

        def update(index):
            close_old_connections()
            try:
                stale_user = User.objects.get(pk=user.pk)
                client = APIClient(secure=True)
                client.force_authenticate(stale_user)
                barrier.wait(timeout=10)
                fields = {"first_name": "Updated"} if index == 0 else {"last_name": "Surname"}
                fields["profile_image_upload_id"] = str(sessions[index].id)
                return client.patch("/api/auth/me/", fields, format="json").status_code
            finally:
                connections.close_all()

        with patch("apps.accounts.serializers.R2MediaStorage") as storage:
            storage.return_value.public_url.side_effect = lambda key: f"https://media.example/{key}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(update, range(2)))
        self.assertEqual(results, [200, 200])
        user.refresh_from_db()
        self.assertEqual((user.first_name, user.last_name), ("Updated", "Surname"))
        self.assertIn(user.profile_image_r2_key, ["final/0", "final/1"])
        self.assertEqual(ProfileImageUploadSession.objects.filter(attached_at__isnull=False).count(), 2)
