"""Mocked Story recovery tests. No Meta, R2 or database calls are made."""

from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.common.media_storage.base import ObjectMetadata, ObjectReader
from apps.common.media_storage.exceptions import MediaStorageError
from apps.common.media_storage.r2 import PinnedR2VideoStorage, R2MediaStorage
from apps.integrations.meta.exceptions import MetaAPIError, MetaStoryTransferError
from apps.integrations.meta.client import MetaAPIClient
from apps.posts.publishing import facebook_video_story as story


@override_settings(META_CREDENTIAL_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                   META_STORY_PREVIOUS_ENCRYPTION_KEYS=[])
class FacebookVideoStoryRecoveryTests(SimpleTestCase):
    def setUp(self):
        self.target = SimpleNamespace(pk="target", provider_state={}, save=Mock())
        self.media = SimpleNamespace(
            pk="media", storage_provider="R2", r2_object_key="object",
            r2_upload_session_id="session",
            r2_upload_session=SimpleNamespace(metadata={"verified_r2_etag": '"etag"'}),
            file_size=10,
        )
        self.api = Mock()
        self.api.post.side_effect = self.post
        self.api.get.return_value = self.status("complete", 10)
        # The baseline recovery scenarios model a lost upload acknowledgement.
        # Tests for the explicit successful acknowledgement set a 2xx body
        # containing success=true themselves.
        self.api.upload_story_video.side_effect = MetaStoryTransferError("transport_error")
        self.storage = Mock()
        self.storage.get_metadata.return_value = ObjectMetadata(
            key="object", size=10, content_type="video/mp4", etag='"etag"',
        )
        self.storage.open_file.side_effect = self.open_file
        self.patches = [
            patch.object(story.PostPlatform.objects, "select_for_update",
                         return_value=Mock(get=Mock(return_value=self.target))),
            patch.object(story.transaction, "atomic", return_value=__import__("contextlib").nullcontext()),
            patch.object(story, "R2MediaStorage", return_value=self.storage),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    @staticmethod
    def status(status, offset):
        return {"status": {"uploading_phase": {"status": status, "bytes_transfered": offset},
                           "publishing_phase": {"publish_status": "not_published"}}}

    @staticmethod
    def post(path, *, access_token, data):
        if data["upload_phase"] == "START":
            return {"video_id": "video", "upload_url": "https://rupload.facebook.com/test"}
        return {"success": True, "post_id": "story"}

    @staticmethod
    def open_file(key, *, expected_etag, offset, expected_size):
        return ObjectReader(BytesIO(b"0123456789"[offset:]), expected_size - offset)

    @property
    def state(self):
        return self.target.provider_state[story.STATE_KEY]

    def run_story(self):
        return story.publish_facebook_video_story(
            api=self.api, token="test-token", page_id="page",
            target=self.target, media=self.media,
        )

    def due(self):
        self.state["next_attempt_at"] = (timezone.now() - timedelta(seconds=1)).isoformat()

    def test_explicit_upload_ack_is_persisted_then_finishes_immediately(self):
        self.api.upload_story_video.side_effect = None
        self.api.upload_story_video.return_value = {"success": True}
        saved_phases = []
        save_state = story._save

        def capture_saved_phase(target_id, lease_owner, state, **changes):
            if changes.get("phase"):
                saved_phases.append(changes["phase"])
            return save_state(target_id, lease_owner, state, **changes)

        with patch.object(story, "_save", side_effect=capture_saved_phase):
            self.assertEqual(self.run_story(), {"external_post_id": "story"})
        self.assertEqual(self.state["phase"], "PUBLISHED")
        self.assertLess(saved_phases.index("UPLOAD_COMPLETE"), saved_phases.index("FINISH_INTENT"))
        self.assertIsNone(self.state["encrypted_upload_url"])
        self.api.get.assert_not_called()
        self.assertEqual(self.api.post.call_count, 2)
        self.assertEqual(
            [call.kwargs["data"]["upload_phase"] for call in self.api.post.call_args_list],
            ["START", "FINISH"],
        )
        self.assertEqual(self.run_story(), {"external_post_id": "story"})
        self.assertEqual(self.api.post.call_count, 2)

    def test_missing_upload_ack_uses_status_reconciliation(self):
        self.api.upload_story_video.side_effect = None
        self.api.upload_story_video.return_value = {"accepted": True}
        self.api.get.return_value = self.status("complete", 10)
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        self.assertEqual(self.run_story(), {"external_post_id": "story"})
        self.api.get.assert_called_once()
        self.assertEqual(
            [call.kwargs["data"]["upload_phase"] for call in self.api.post.call_args_list],
            ["START", "FINISH"],
        )

    def test_ssl_before_or_during_transfer_resumes_only_at_meta_offset(self):
        for offset in (0, 4):
            with self.subTest(offset=offset):
                self.target.provider_state = {}
                self.api.reset_mock()
                self.api.upload_story_video.side_effect = [MetaStoryTransferError("transport_error"), {"success": True}]
                self.api.get.return_value = self.status("in_progress", offset)
                with self.assertRaises(story.FacebookStoryPending):
                    self.run_story()
                self.due()
                self.assertEqual(self.run_story()["external_post_id"], "story")
                self.assertEqual(self.api.upload_story_video.call_args.kwargs["offset"], offset)
                self.assertEqual(self.storage.open_file.call_args.kwargs["expected_etag"], '"etag"')
                self.assertEqual(self.api.post.call_args.kwargs["data"]["upload_phase"], "FINISH")

    def test_full_transfer_without_ack_does_not_reupload(self):
        self.api.upload_story_video.side_effect = MetaStoryTransferError("transport_error")
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        self.assertEqual(self.run_story()["external_post_id"], "story")
        self.api.upload_story_video.assert_called_once()

    def test_start_response_lost_never_restarts(self):
        self.api.post.side_effect = MetaAPIError("transport failure")
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.api.post.assert_called_once()

    def test_crashed_external_intents_never_take_over_writes(self):
        for phase in ("START_INTENT",):
            with self.subTest(phase=phase):
                self.target.provider_state = {}
                with self.assertRaises(story.FacebookStoryPending):
                    self.run_story()
                self.state.update(phase=phase, owner="old-worker",
                                  lease_until=(timezone.now() - timedelta(seconds=1)).isoformat())
                self.api.reset_mock()
                with self.assertRaises(story.FacebookStoryUnresolved):
                    self.run_story()
                self.api.post.assert_not_called()
                self.api.upload_story_video.assert_not_called()

    def test_crash_during_upload_reconciles_meta_before_resume(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.state.update(phase="UPLOAD_INTENT", upload_ack=False, owner="old-worker",
                          lease_until=(timezone.now() - timedelta(seconds=1)).isoformat())
        self.due()
        self.api.reset_mock()
        self.api.get.return_value = self.status("in_progress", 4)
        self.api.upload_story_video.return_value = {"success": True}
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.api.get.assert_called_once()
        self.assertEqual(self.api.upload_story_video.call_args.kwargs["offset"], 4)

    def test_crash_during_finish_only_reconciles(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.state.update(phase="FINISH_INTENT", owner="old-worker",
                          lease_until=(timezone.now() - timedelta(seconds=1)).isoformat())
        self.api.reset_mock()
        self.api.get.return_value = {"data": [{"media_id": "video", "status": "PUBLISHED", "post_id": "story"}]}
        self.assertEqual(self.run_story()["external_post_id"], "story")
        self.api.post.assert_not_called()
        self.api.upload_story_video.assert_not_called()

    def test_active_duplicate_does_not_write(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.state.update(owner="worker", lease_until=(timezone.now() + timedelta(minutes=1)).isoformat())
        self.api.reset_mock()
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.api.post.assert_not_called()
        self.api.upload_story_video.assert_not_called()

    def test_finish_response_lost_reconciles_without_repeating_finish(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        self.api.post.side_effect = MetaAPIError("transport failure")
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        self.api.get.return_value = {"data": [{"media_id": "video", "status": "PUBLISHED", "post_id": "story"}]}
        self.assertEqual(self.run_story()["external_post_id"], "story")
        self.assertEqual(self.api.post.call_count, 2)

    def test_invalid_or_expired_session_never_restarts(self):
        self.api.upload_story_video.side_effect = MetaAPIError("rejected", status_code=410)
        self.api.get.return_value = self.status("in_progress", 3)
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.api.upload_story_video.assert_called_once()
        self.api.post.assert_called_once()

    def test_invalid_offsets_and_missing_identity_stop_resume(self):
        for offset in (-1, 11, True, "bad"):
            with self.subTest(offset=offset):
                with self.assertRaises(ValueError):
                    story.parse_upload_status(self.status("in_progress", offset), 10)
        self.media.r2_upload_session.metadata = {}
        self.api.upload_story_video.side_effect = MetaStoryTransferError("transport_error")
        self.api.get.return_value = self.status("in_progress", 2)
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.api.upload_story_video.assert_called_once()

    def test_r2_range_failure_prevents_finish(self):
        self.storage.open_file.side_effect = MediaStorageError("source unavailable")
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.api.upload_story_video.assert_not_called()
        self.api.post.assert_called_once()

    def test_changed_source_and_certificate_failure_stop_resume(self):
        self.api.upload_story_video.side_effect = MetaStoryTransferError("certificate_verification_failed")
        self.api.get.return_value = self.status("in_progress", 2)
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.api.upload_story_video.assert_called_once()

    def test_encryption_rotation_and_host_validation(self):
        old = Fernet.generate_key().decode()
        new = Fernet.generate_key().decode()
        with self.settings(META_CREDENTIAL_ENCRYPTION_KEY=old):
            encrypted = story._encrypt_url("https://rupload.facebook.com/test")
        with self.settings(META_CREDENTIAL_ENCRYPTION_KEY=new, META_STORY_PREVIOUS_ENCRYPTION_KEYS=[old]):
            self.assertEqual(story._decrypt_url(encrypted), "https://rupload.facebook.com/test")
        with self.settings(META_CREDENTIAL_ENCRYPTION_KEY=new):
            with self.assertRaises(ValueError):
                story._decrypt_url(encrypted)
        with self.assertRaises(ValueError):
            story._encrypt_url("https://untrusted.example/test")

    def test_recovery_budget_exhaustion_stops(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        self.state["checks"] = story.MAX_CHECKS
        self.api.get.side_effect = MetaAPIError("unavailable")
        with self.assertRaises(story.FacebookStoryUnresolved):
            self.run_story()
        self.assertEqual(self.state["phase"], "UNRESOLVED")

    def test_status_diagnostics_are_sanitized_and_include_allowlisted_fields(self):
        payload = {
            "status": {
                "video_status": "processing",
                "uploading_phase": {
                    "status": "in_progress", "bytes_transfered": "10", "total_bytes": 10,
                    "errors": [{
                        "code": 190, "error_subcode": 42,
                        "message": "bad https://rupload.facebook.com/path?access_token=SECRET token=HIDDEN",
                    }],
                },
                "processing_phase": {"status": "not_started"},
                "publishing_phase": {"status": "not_started"},
            },
        }
        api = SimpleNamespace(last_response_status_code=200)
        state = {"phase": "CHECK_UPLOAD", "checks": 2, "transfers": 1}

        with self.assertLogs("apps.posts.publishing.facebook_video_story", level="INFO") as logs:
            story._log_status_response("target-1", state, api, payload)

        output = "\n".join(logs.output)
        for expected in (
            "target_id=target-1", "http_status=200", "upload_status=in_progress",
            "bytes_transfered=10", "total_bytes=10", "processing_status=not_started",
            "publishing_status=not_started", "video_status=processing",
            "meta_error_code=190", "meta_error_subcode=42", "phase=CHECK_UPLOAD",
            "checks=2", "transfers=1", "[redacted-url]", "[redacted]",
        ):
            self.assertIn(expected, output)
        self.assertNotIn("SECRET", output)
        self.assertNotIn("HIDDEN", output)
        self.assertNotIn("rupload.facebook.com", output)

    def test_status_defer_logs_persisted_recovery_schedule(self):
        with self.assertRaises(story.FacebookStoryPending):
            self.run_story()
        self.due()
        state, owner = story._claim(self.target.pk, self.media)

        with self.assertLogs("apps.posts.publishing.facebook_video_story", level="INFO") as logs:
            with self.assertRaises(story.FacebookStoryPending):
                story._defer(
                    self.target.pk, owner, state, "upload_processing",
                    status_response={"status": {}}, status_http_status=200,
                )

        output = "\n".join(logs.output)
        self.assertIn("decision=deferred_check", output)
        self.assertIn("next_attempt_at=", output)
        self.assertIn("recovery_task_scheduled=True", output)
        self.assertIn("recovery_task_dispatched=false", output)


class PinnedR2ReadTests(SimpleTestCase):
    def test_conditional_range_and_invalid_response_cleanup(self):
        body = BytesIO(b"456789")
        client = Mock()
        client.get_object.return_value = {
            "Body": body, "ETag": '"etag"', "ContentLength": 6,
            "ContentRange": "bytes 4-9/10",
        }
        storage = R2MediaStorage(client=client, configuration=SimpleNamespace(bucket_name="bucket"))
        with storage.open_file("key", expected_etag='"etag"', offset=4, expected_size=10) as reader:
            self.assertEqual(reader.stream.read(), b"456789")
        client.get_object.assert_called_once_with(
            Bucket="bucket", Key="key", IfMatch='"etag"', Range="bytes=4-",
        )
        self.assertTrue(body.closed)
        bad = BytesIO(b"bad")
        client.get_object.return_value = {"Body": bad, "ETag": '"changed"'}
        with self.assertRaises(MediaStorageError):
            storage.open_file("key", expected_etag='"etag"')
        self.assertTrue(bad.closed)

    def test_missing_validator_is_rejected(self):
        with self.assertRaises(MediaStorageError):
            PinnedR2VideoStorage(Mock(), None, 10)


class MetaStoryUploadClientTests(SimpleTestCase):
    @patch("apps.integrations.meta.client.requests.post")
    def test_upload_streams_confirmed_offset_without_disabling_tls(self, post):
        post.return_value = SimpleNamespace(status_code=200, ok=True, json=lambda: {"success": True})
        client = MetaAPIClient()
        response = client.upload_story_video(
            "https://rupload.facebook.com/video-upload/id", access_token="secret",
            video_file=BytesIO(b"789"), file_size=10, offset=7,
        )
        self.assertTrue(response["success"])
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://rupload.facebook.com/video-upload/id")
        self.assertEqual(kwargs["headers"]["offset"], "7")
        self.assertEqual(kwargs["headers"]["file_size"], "10")
        self.assertEqual(kwargs["headers"]["Content-Length"], "3")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertNotIn("verify", kwargs)
        self.assertEqual(kwargs["data"].read(), b"789")

    @patch("apps.integrations.meta.client.requests.post")
    def test_ssl_failure_is_sanitized(self, post):
        import requests
        post.side_effect = requests.exceptions.SSLError("private url token=secret")
        with self.assertRaises(MetaStoryTransferError) as caught:
            MetaAPIClient().upload_story_video(
                "https://rupload.facebook.com/path?secret=hidden",
                access_token="secret", video_file=BytesIO(b"x"), file_size=1, offset=0,
            )
        self.assertNotIn("secret", str(caught.exception))
