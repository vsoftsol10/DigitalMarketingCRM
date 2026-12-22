from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.common.media_storage.base import ObjectMetadata
from apps.common.media_storage.exceptions import (
    MediaStorageConfigurationError,
    MediaStorageError,
)
from apps.common.media_storage.video_metadata import VideoMetadataError
from apps.common.models import R2UploadSession
from apps.common.tasks import (
    inspect_r2_video_metadata_task,
    recover_stale_r2_video_inspections_task,
    r2_worker_storage_diagnostic_task,
)
from apps.organizations.models import Organization


class R2VideoInspectionTaskTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="r2-video-task@example.com",
            first_name="Video",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-R2-TASK",
            name="R2 Task",
            slug="r2-task",
            industry="Retail",
            created_by=self.user,
        )
        self.processing_token = "2dc6c49b-9cec-45ae-9670-d1ee4f9d63e7"
        self.session = R2UploadSession.objects.create(
            user=self.user,
            organization=self.organization,
            object_key="organizations/r2/media/video.mp4",
            original_filename="video.mp4",
            content_type="video/mp4",
            media_type="VIDEO",
            expected_size=1024,
            status=R2UploadSession.Status.PROCESSING,
            expires_at=timezone.now() + timedelta(hours=1),
            processing_token=self.processing_token,
            processing_lease_expires_at=timezone.now() + timedelta(minutes=2),
        )

    @patch("apps.common.tasks.R2MediaStorage")
    @patch("apps.common.tasks.R2Configuration.from_django_settings")
    def test_worker_diagnostic_verifies_metadata_without_returning_secrets(
        self, configuration_factory, storage_class
    ):
        configuration = type(
            "Config",
            (),
            {"bucket_name": "test-r2-bucket"},
        )()
        configuration_factory.return_value = configuration
        storage_class.return_value.client = object()

        result = r2_worker_storage_diagnostic_task.run(str(self.session.id))

        storage_class.return_value.get_metadata.assert_called_once_with(
            self.session.object_key
        )
        self.assertTrue(result["configuration_valid"])
        self.assertTrue(result["boto3_available"])
        self.assertTrue(result["metadata_retrieval_ok"])
        self.assertEqual(result["bucket_name"], "test-r2-bucket")
        self.assertNotIn("access_key_id", result)
        self.assertNotIn("secret_access_key", result)

    @patch("apps.common.tasks.R2MediaStorage")
    @patch("apps.common.tasks.R2Configuration.from_django_settings")
    def test_worker_diagnostic_reports_safe_client_initialization_failure(
        self, configuration_factory, storage_class
    ):
        configuration_factory.return_value = type(
            "Config",
            (),
            {"bucket_name": "test-r2-bucket"},
        )()

        class BrokenStorage:
            @property
            def client(self):
                raise MediaStorageConfigurationError("boto3 dependency unavailable")

        storage_class.side_effect = lambda **_kwargs: BrokenStorage()

        result = r2_worker_storage_diagnostic_task.run(str(self.session.id))

        self.assertTrue(result["configuration_valid"])
        self.assertFalse(result["boto3_available"])
        self.assertFalse(result["metadata_retrieval_ok"])
        self.assertEqual(result["error_type"], "MediaStorageConfigurationError")

    def mock_storage(self, storage_class):
        storage = storage_class.return_value
        storage.get_metadata.return_value = ObjectMetadata(
            key=self.session.object_key,
            size=self.session.expected_size,
            content_type=self.session.content_type,
            etag='"verified-test-etag"',
        )
        storage.read_prefix.return_value = bytes.fromhex("000000186674797069736f6d")
        return storage

    @patch("apps.common.tasks.extract_video_metadata")
    @patch("apps.common.tasks.R2MediaStorage")
    def test_task_persists_verified_metadata_idempotently(
        self, storage_class, extract_metadata
    ):
        storage = self.mock_storage(storage_class)
        extract_metadata.return_value = {
            "duration": 12.5,
            "width": 1080,
            "height": 1920,
            "frame_rate": 29.97,
        }

        result = inspect_r2_video_metadata_task.run(
            str(self.session.id), self.processing_token
        )

        self.session.refresh_from_db()
        self.assertEqual(result["status"], R2UploadSession.Status.COMPLETED)
        self.assertEqual(self.session.status, R2UploadSession.Status.COMPLETED)
        self.assertEqual(self.session.actual_size, 1024)
        self.assertEqual(self.session.metadata["duration"], 12.5)
        self.assertEqual(self.session.metadata["verified_r2_etag"], '"verified-test-etag"')
        self.assertIsNone(self.session.processing_token)
        duplicate = inspect_r2_video_metadata_task.run(
            str(self.session.id), self.processing_token
        )
        self.assertEqual(duplicate, {"skipped": True})
        storage.get_metadata.assert_called_once()
        extract_metadata.assert_called_once()

    @patch("apps.common.tasks.R2MediaStorage")
    def test_invalid_video_signature_marks_session_failed(self, storage_class):
        storage = self.mock_storage(storage_class)
        storage.read_prefix.return_value = b"not an mp4 signature"

        result = inspect_r2_video_metadata_task.run(
            str(self.session.id), self.processing_token
        )

        self.session.refresh_from_db()
        self.assertEqual(result["status"], R2UploadSession.Status.FAILED)
        self.assertEqual(self.session.processing_error_code, "VIDEO_VALIDATION_FAILED")

    @patch("apps.common.tasks.R2MediaStorage")
    def test_oversized_or_mismatched_object_fails_without_running_probe(self, storage_class):
        storage = self.mock_storage(storage_class)
        storage.get_metadata.return_value = ObjectMetadata(
            key=self.session.object_key,
            size=self.session.expected_size + 1,
            content_type=self.session.content_type,
        )
        with patch("apps.common.tasks.extract_video_metadata") as extract:
            result = inspect_r2_video_metadata_task.run(
                str(self.session.id), self.processing_token
            )

        self.session.refresh_from_db()
        self.assertEqual(result["status"], R2UploadSession.Status.FAILED)
        extract.assert_not_called()

    @patch("apps.common.tasks.extract_video_metadata")
    @patch("apps.common.tasks.R2MediaStorage")
    def test_failed_metadata_extraction_marks_session_with_safe_error(
        self, storage_class, extract_metadata
    ):
        self.mock_storage(storage_class)
        extract_metadata.side_effect = VideoMetadataError("private probe details")

        result = inspect_r2_video_metadata_task.run(
            str(self.session.id), self.processing_token
        )

        self.session.refresh_from_db()
        self.assertEqual(result["status"], R2UploadSession.Status.FAILED)
        self.assertEqual(self.session.processing_error_code, "VIDEO_VALIDATION_FAILED")
        self.assertNotIn("private probe details", self.session.processing_error_message)

    @patch("apps.common.tasks.R2MediaStorage")
    def test_transient_storage_error_retries_without_losing_processing_state(
        self, storage_class
    ):
        storage_class.return_value.get_metadata.side_effect = MediaStorageError(
            "temporary network failure"
        )
        with patch.object(
            inspect_r2_video_metadata_task,
            "retry",
            side_effect=RuntimeError("retry requested"),
        ) as retry:
            with self.assertRaisesRegex(RuntimeError, "retry requested"):
                inspect_r2_video_metadata_task.run(
                    str(self.session.id), self.processing_token
                )

        self.session.refresh_from_db()
        self.assertEqual(self.session.status, R2UploadSession.Status.PROCESSING)
        self.assertIsNone(self.session.processing_worker_token)
        self.assertTrue(self.session.processing_lease_expires_at > timezone.now())
        retry.assert_called_once()

    @patch("apps.common.tasks.enqueue_video_metadata_inspection")
    def test_stale_processing_session_is_recovered_with_new_token(self, enqueue):
        self.session.processing_lease_expires_at = timezone.now() - timedelta(seconds=1)
        self.session.processing_attempts = 1
        self.session.save(update_fields=[
            "processing_lease_expires_at",
            "processing_attempts",
        ])

        result = recover_stale_r2_video_inspections_task.run()

        self.session.refresh_from_db()
        self.assertEqual(result["requeued"], 1)
        self.assertNotEqual(str(self.session.processing_token), self.processing_token)
        enqueue.assert_called_once_with(self.session.id, self.session.processing_token)

    @patch("apps.common.tasks.enqueue_video_metadata_inspection")
    def test_recovery_limit_marks_crashed_session_failed(self, enqueue):
        self.session.processing_lease_expires_at = timezone.now() - timedelta(seconds=1)
        self.session.processing_attempts = 8
        self.session.save(update_fields=[
            "processing_lease_expires_at",
            "processing_attempts",
        ])

        recover_stale_r2_video_inspections_task.run()

        self.session.refresh_from_db()
        self.assertEqual(self.session.status, R2UploadSession.Status.FAILED)
        self.assertEqual(self.session.processing_error_code, "VIDEO_WORKER_RECOVERY_LIMIT")
        self.assertTrue(self.session.processing_retryable)
        enqueue.assert_not_called()
