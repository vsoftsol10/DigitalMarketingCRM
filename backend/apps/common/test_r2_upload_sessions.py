from datetime import timedelta
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections
from django.test import TestCase, override_settings
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.common.media_storage.base import ObjectMetadata
from apps.common.media_storage.exceptions import MediaStorageError
from apps.common.models import R2UploadSession
from apps.organizations.models import Organization


@override_settings(
    MEDIA_UPLOAD_MAX_IMAGE_BYTES=100_000_000,
    MEDIA_UPLOAD_MAX_VIDEO_BYTES=1_073_741_824,
    MEDIA_UPLOAD_ALLOWED_IMAGE_TYPES=("image/jpeg", "image/png", "image/webp"),
    MEDIA_UPLOAD_ALLOWED_VIDEO_TYPES=("video/mp4", "video/quicktime"),
    R2_UPLOAD_URL_TTL_SECONDS=600,
    R2_UPLOAD_SESSION_TTL_SECONDS=3600,
)
class R2UploadSessionAPITests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="r2-owner@example.com", first_name="Owner", password="password"
        )
        self.other_user = User.objects.create_user(
            email="r2-other@example.com", first_name="Other", password="password"
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-R2-UPLOAD",
            name="R2 Upload",
            slug="r2-upload",
            industry="Retail",
            created_by=self.user,
        )
        self.client = APIClient(secure=True)
        self.client.force_authenticate(self.user)
        self.create_url = "/api/media/organizations/ORG-R2-UPLOAD/upload-sessions/"
        self.complete_url = self.create_url + "complete/"
        self.status_url = self.create_url

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_authenticated_owner_receives_scoped_presigned_upload(self, storage_class):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"

        response = self.client.post(
            self.create_url,
            {"filename": "launch-image.jpg", "content_type": "image/jpeg", "file_size": 2048},
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        data = response.data["data"]
        session = R2UploadSession.objects.get(id=data["upload_id"])
        self.assertTrue(session.object_key.startswith(f"organizations/{self.organization.pk}/media/"))
        self.assertTrue(session.object_key.endswith(".jpg"))
        self.assertEqual(data["method"], "PUT")
        self.assertEqual(data["status"], R2UploadSession.Status.PENDING)
        self.assertEqual(data["headers"], {"Content-Type": "image/jpeg"})
        self.assertEqual(data["upload_url"], "https://signed.example/put")
        storage.create_upload_url.assert_called_once_with(
            session.object_key,
            content_type="image/jpeg",
            expires_in=600,
        )
        self.assertNotIn("ACCESS_KEY", str(response.data))

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_unauthenticated_and_non_owner_requests_are_rejected(self, storage_class):
        anonymous = APIClient(secure=True)
        self.assertEqual(
            anonymous.post(
                self.create_url,
                {"filename": "x.jpg", "content_type": "image/jpeg", "file_size": 1},
                format="json",
            ).status_code,
            401,
        )

        self.client.force_authenticate(self.other_user)
        response = self.client.post(
            self.create_url,
            {"filename": "x.jpg", "content_type": "image/jpeg", "file_size": 1},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        storage_class.assert_not_called()

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_invalid_type_size_and_filename_are_rejected_before_signing(self, storage_class):
        bad_inputs = (
            {"filename": "file.svg", "content_type": "image/svg+xml", "file_size": 1},
            {"filename": "file.jpg", "content_type": "image/jpeg", "file_size": 100_000_001},
            {"filename": "file.mp4", "content_type": "video/mp4", "file_size": 1_073_741_825},
            {"filename": "../file.jpg", "content_type": "image/jpeg", "file_size": 10},
            {"filename": "file.png", "content_type": "image/jpeg", "file_size": 10},
        )
        for payload in bad_inputs:
            with self.subTest(payload=payload):
                self.assertEqual(
                    self.client.post(self.create_url, payload, format="json").status_code,
                    400,
                )
        storage_class.assert_not_called()
        self.assertFalse(R2UploadSession.objects.exists())

    @patch("apps.common.media_upload_views.Image.open")
    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_completion_verifies_size_and_content_type_before_marking_complete(
        self, storage_class, image_open
    ):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        create_response = self.client.post(
            self.create_url,
            {"filename": "launch-image.webp", "content_type": "image/webp", "file_size": 2048},
            format="json",
        )
        upload_id = create_response.data["data"]["upload_id"]
        session = R2UploadSession.objects.get(id=upload_id)

        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=2048,
            content_type="image/webp",
        )
        storage.read_prefix.return_value = b"RIFF\x00\x00\x00\x00WEBP"
        storage.open_file.return_value.__enter__.return_value.stream.read.return_value = (
            b"RIFF\x00\x00\x00\x00WEBP"
        )
        image = image_open.return_value.__enter__.return_value
        image.width = 100
        image.height = 100
        image.format = "WEBP"
        response = self.client.post(self.complete_url, {"upload_id": upload_id}, format="json")

        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, R2UploadSession.Status.COMPLETED)
        self.assertEqual(session.actual_size, 2048)
        self.assertEqual(
            session.metadata,
            {"content_type": "image/webp", "width": 100, "height": 100, "format": "WEBP"},
        )
        storage.get_metadata.assert_called_once_with(session.object_key)
        storage.read_prefix.assert_called_once_with(session.object_key)

    @patch("apps.common.media_upload_views.R2MediaStorage")
    @patch("apps.common.tasks.enqueue_video_metadata_inspection")
    def test_video_completion_queues_async_metadata_inspection(
        self, enqueue_task, storage_class
    ):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        create_response = self.client.post(
            self.create_url,
            {"filename": "clip.mp4", "content_type": "video/mp4", "file_size": 2048},
            format="json",
        )
        upload_id = create_response.data["data"]["upload_id"]
        session = R2UploadSession.objects.get(id=upload_id)
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=2048,
            content_type="video/mp4",
        )
        storage.read_prefix.return_value = b"\x00\x00\x00\x18ftypisom"

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.complete_url, {"upload_id": upload_id}, format="json"
            )

        self.assertEqual(response.status_code, 202)
        session.refresh_from_db()
        self.assertEqual(session.status, R2UploadSession.Status.PROCESSING)
        self.assertEqual(response.data["data"]["status"], "PROCESSING")
        self.assertTrue(session.processing_token)
        enqueue_task.assert_called_once_with(session.id, session.processing_token)
        duplicate = self.client.post(
            self.complete_url, {"upload_id": upload_id}, format="json"
        )
        self.assertEqual(duplicate.status_code, 202)
        self.assertEqual(duplicate.data["data"]["status"], "PROCESSING")
        enqueue_task.assert_called_once()

    @patch("apps.common.media_upload_views.R2MediaStorage")
    @patch("apps.common.tasks.enqueue_video_metadata_inspection")
    def test_image_completion_remains_synchronous_and_status_endpoint_is_scoped(
        self, enqueue_task, storage_class
    ):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        response = self.client.post(
            self.create_url,
            {"filename": "launch-image.jpg", "content_type": "image/jpeg", "file_size": 4},
            format="json",
        )
        upload_id = response.data["data"]["upload_id"]
        session = R2UploadSession.objects.get(id=upload_id)
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=4,
            content_type="image/jpeg",
        )
        storage.read_prefix.return_value = bytes([0xFF, 0xD8, 0xFF, 0xE0])
        storage.open_file.return_value.__enter__.return_value.stream.read.return_value = (
            bytes([0xFF, 0xD8, 0xFF, 0xE0])
        )

        image = type("ImageFixture", (), {
            "width": 100,
            "height": 100,
            "format": "JPEG",
            "verify": lambda self: None,
        })()
        with patch(
            "apps.common.media_upload_views.Image.open",
            side_effect=[nullcontext(image), nullcontext(image)],
        ):
            completed = self.client.post(
                self.complete_url, {"upload_id": upload_id}, format="json"
            )

        self.assertEqual(completed.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, R2UploadSession.Status.COMPLETED)
        self.assertEqual(completed.data["data"]["metadata"]["width"], 100)
        enqueue_task.assert_not_called()
        already_completed = self.client.post(
            self.complete_url, {"upload_id": upload_id}, format="json"
        )
        self.assertEqual(already_completed.status_code, 200)
        self.assertEqual(
            already_completed.data["data"]["metadata"],
            completed.data["data"]["metadata"],
        )
        self.assertEqual(
            self.client.get(self.status_url + f"{upload_id}/status/").status_code,
            200,
        )

        self.client.force_authenticate(self.other_user)
        self.assertEqual(
            self.client.get(self.status_url + f"{upload_id}/status/").status_code,
            403,
        )


    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_completion_rejects_payload_with_invalid_media_signature(self, storage_class):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        upload_id = self.client.post(
            self.create_url,
            {"filename": "photo.jpg", "content_type": "image/jpeg", "file_size": 100},
            format="json",
        ).data["data"]["upload_id"]
        session = R2UploadSession.objects.get(id=upload_id)
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=100,
            content_type="image/jpeg",
        )
        storage.read_prefix.return_value = b"not a jpeg payload"

        response = self.client.post(self.complete_url, {"upload_id": upload_id}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            R2UploadSession.objects.get(id=upload_id).status,
            R2UploadSession.Status.PENDING,
        )

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_completion_rejects_actual_size_mismatch(self, storage_class):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        upload_id = self.client.post(
            self.create_url,
            {"filename": "photo.jpg", "content_type": "image/jpeg", "file_size": 100},
            format="json",
        ).data["data"]["upload_id"]
        session = R2UploadSession.objects.get(id=upload_id)
        storage.get_metadata.return_value = ObjectMetadata(
            key=session.object_key,
            size=99,
            content_type="image/jpeg",
        )

        response = self.client.post(
            self.complete_url, {"upload_id": upload_id}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        storage.read_prefix.assert_not_called()
        self.assertEqual(
            R2UploadSession.objects.get(id=upload_id).status,
            R2UploadSession.Status.PENDING,
        )

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_missing_object_does_not_complete_session(self, storage_class):
        storage = storage_class.return_value
        storage.create_upload_url.return_value = "https://signed.example/put"
        storage.public_url.side_effect = lambda key: f"https://media.example/{key}"
        upload_id = self.client.post(
            self.create_url,
            {"filename": "photo.jpg", "content_type": "image/jpeg", "file_size": 100},
            format="json",
        ).data["data"]["upload_id"]
        storage.get_metadata.side_effect = MediaStorageError("R2 object was not found.")

        response = self.client.post(self.complete_url, {"upload_id": upload_id}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            R2UploadSession.objects.get(id=upload_id).status,
            R2UploadSession.Status.PENDING,
        )

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_storage_errors_return_generic_service_unavailable(self, storage_class):
        storage_class.return_value.create_upload_url.side_effect = MediaStorageError(
            "provider request contained private diagnostic details"
        )

        response = self.client.post(
            self.create_url,
            {"filename": "photo.jpg", "content_type": "image/jpeg", "file_size": 100},
            format="json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private diagnostic details", str(response.data))
        self.assertFalse(R2UploadSession.objects.exists())

    @patch("apps.common.media_upload_views.R2MediaStorage")
    def test_expired_session_is_rejected_without_r2_lookup(self, storage_class):
        session = R2UploadSession.objects.create(
            user=self.user,
            organization=self.organization,
            object_key=f"organizations/{self.organization.pk}/media/expired.jpg",
            original_filename="expired.jpg",
            content_type="image/jpeg",
            media_type="IMAGE",
            expected_size=10,
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.client.post(
            self.complete_url, {"upload_id": str(session.id)}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, R2UploadSession.Status.EXPIRED)
        storage_class.assert_not_called()


class ConcurrentR2VideoCompletionTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = User.objects.create_user(
            email="r2-concurrent@example.com",
            first_name="Concurrent",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-R2-CONCURRENT",
            name="R2 Concurrent",
            slug="r2-concurrent",
            industry="Retail",
            created_by=self.user,
        )
        self.session = R2UploadSession.objects.create(
            user=self.user,
            organization=self.organization,
            object_key="organizations/concurrent/media/video.mp4",
            original_filename="video.mp4",
            content_type="video/mp4",
            media_type="VIDEO",
            expected_size=128,
            expires_at=timezone.now() + timedelta(hours=1),
        )

    @patch("apps.common.media_upload_views.R2MediaStorage")
    @patch("apps.common.tasks.enqueue_video_metadata_inspection")
    def test_concurrent_completion_requests_dispatch_only_one_worker(
        self, enqueue_task, storage_class
    ):
        barrier = Barrier(2)
        storage = storage_class.return_value

        def get_metadata(_key):
            barrier.wait(timeout=10)
            return ObjectMetadata(
                key=self.session.object_key,
                size=128,
                content_type="video/mp4",
            )

        storage.get_metadata.side_effect = get_metadata
        storage.read_prefix.return_value = bytes.fromhex("000000186674797069736f6d")
        url = "/api/media/organizations/ORG-R2-CONCURRENT/upload-sessions/complete/"

        def complete_request():
            close_old_connections()
            try:
                client = APIClient(secure=True)
                client.force_authenticate(self.user)
                return client.post(
                    url,
                    {"upload_id": str(self.session.id)},
                    format="json",
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: complete_request(), range(2)))

        self.session.refresh_from_db()
        self.assertEqual(responses, [202, 202])
        self.assertEqual(self.session.status, R2UploadSession.Status.PROCESSING)
        enqueue_task.assert_called_once_with(self.session.id, self.session.processing_token)
