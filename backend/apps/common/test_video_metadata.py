import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase

from .media_storage.video_metadata import (
    VideoMetadataError,
    VideoMetadataToolUnavailable,
    extract_video_metadata,
)


VIDEO_PROBE_RESPONSE = json.dumps(
    {
        "streams": [
            {
                "width": 1080,
                "height": 1920,
                "duration": "12.5",
                "avg_frame_rate": "30000/1001",
            }
        ],
        "format": {"duration": "12.5"},
    }
)


class R2VideoMetadataTests(SimpleTestCase):
    databases = set()

    def setUp(self):
        self.storage = Mock()
        self.storage.create_download_url = None
        reader = Mock()
        reader.stream = BytesIO(b"verified-video-bytes")
        self.storage.open_file.return_value = MagicMock()
        self.storage.open_file.return_value.__enter__.return_value = reader

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_extracts_duration_dimensions_and_fractional_frame_rate(
        self, which, run
    ):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "width": 1080,
                            "height": 1920,
                            "duration": "12.5",
                            "avg_frame_rate": "30000/1001",
                            "r_frame_rate": "30/1",
                        }
                    ],
                    "format": {"duration": "12.5"},
                }
            ),
        )

        result = extract_video_metadata(
            self.storage,
            "organizations/org/media/clip.mp4",
            expected_size=len(b"verified-video-bytes"),
            max_size=1024,
            content_type="video/mp4",
        )

        self.assertEqual(result["width"], 1080)
        self.assertEqual(result["height"], 1920)
        self.assertEqual(result["duration"], 12.5)
        self.assertAlmostEqual(result["frame_rate"], 30000 / 1001)
        args, kwargs = run.call_args
        self.assertIn("-protocol_whitelist", args[0])
        self.assertEqual(args[0][args[0].index("-protocol_whitelist") + 1], "file,pipe")
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["timeout"], 30)

    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value=None)
    def test_missing_ffprobe_is_reported_as_infrastructure_unavailable(self, which):
        with self.assertRaises(VideoMetadataToolUnavailable):
            extract_video_metadata(
                self.storage,
                "clip.mp4",
                expected_size=1,
                max_size=10,
                content_type="video/mp4",
            )
        self.storage.open_file.assert_not_called()

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_rejects_metadata_without_required_values(self, which, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {"streams": [{"width": 0, "height": 1920, "avg_frame_rate": "0/0"}]}
            ),
        )

        with self.assertRaises(VideoMetadataError):
            extract_video_metadata(
                self.storage,
                "clip.mp4",
                expected_size=len(b"verified-video-bytes"),
                max_size=1024,
                content_type="video/mp4",
            )

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_rejects_actual_stream_size_overrun_before_running_probe(self, which, run):
        self.storage.open_file.return_value.__enter__.return_value.stream = BytesIO(b"x" * 20)

        with self.assertRaises(VideoMetadataError):
            extract_video_metadata(
                self.storage,
                "clip.mp4",
                expected_size=10,
                max_size=10,
                content_type="video/mp4",
            )

        run.assert_not_called()

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_ffprobe_timeout_rejects_video_safely(self, which, run):
        import subprocess

        run.side_effect = subprocess.TimeoutExpired("ffprobe", 30)
        with self.assertRaises(VideoMetadataError):
            extract_video_metadata(
                self.storage,
                "clip.mov",
                expected_size=len(b"verified-video-bytes"),
                max_size=1024,
                content_type="video/quicktime",
            )

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.R2RangeProbeProxy")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_range_probe_uses_private_loopback_and_does_not_open_full_object(
        self, which, proxy_class, run
    ):
        self.storage.create_download_url = Mock(
            return_value="https://private-signed-url.invalid"
        )
        proxy = proxy_class.return_value
        proxy.__enter__.return_value = proxy
        proxy.url = "http://127.0.0.1:45678/probe/test-token"
        proxy.stats = {
            "range_requests": 2,
            "bytes_retrieved": 128 * 1024,
            "http_requests": 2,
        }
        proxy.failure_code = ""
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=VIDEO_PROBE_RESPONSE,
        )

        result = extract_video_metadata(
            self.storage,
            "organizations/org-1/media/clip.mp4",
            expected_size=58_751_300,
            max_size=100_000_000,
            content_type="video/mp4",
        )

        self.assertEqual(result["duration"], 12.5)
        self.assertEqual(result["width"], 1080)
        self.assertEqual(result["height"], 1920)
        self.assertAlmostEqual(result["frame_rate"], 30000 / 1001)
        self.storage.create_download_url.assert_called_once_with(
            "organizations/org-1/media/clip.mp4",
            expires_in=60,
        )
        self.storage.open_file.assert_not_called()
        command = run.call_args.args[0]
        self.assertIn("http,tcp", command)
        self.assertIn("127.0.0.1", command[-1])
        self.assertNotIn("private-signed-url.invalid", command[-1])
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    @patch("apps.common.media_storage.video_metadata.subprocess.run")
    @patch("apps.common.media_storage.video_metadata.R2RangeProbeProxy")
    @patch("apps.common.media_storage.video_metadata.shutil.which", return_value="/usr/bin/ffprobe")
    def test_range_budget_falls_back_to_bounded_full_file_validation(
        self, which, proxy_class, run
    ):
        self.storage.create_download_url = Mock(
            return_value="https://private-signed-url.invalid"
        )
        proxy = proxy_class.return_value
        proxy.__enter__.return_value = proxy
        proxy.url = "http://127.0.0.1:45678/probe/test-token"
        proxy.stats = {
            "range_requests": 4,
            "bytes_retrieved": 16 * 1024 * 1024,
            "http_requests": 4,
        }
        proxy.failure_code = "range_budget_exceeded"
        run.side_effect = [
            SimpleNamespace(returncode=1, stdout="{}"),
            SimpleNamespace(returncode=0, stdout=VIDEO_PROBE_RESPONSE),
        ]

        result = extract_video_metadata(
            self.storage,
            "organizations/org-1/media/clip.mp4",
            expected_size=len(b"verified-video-bytes"),
            max_size=1024,
            content_type="video/mp4",
        )

        self.assertEqual(result["duration"], 12.5)
        self.storage.open_file.assert_called_once()
        self.assertEqual(run.call_count, 2)
        self.assertIn("file,pipe", run.call_args.args[0])

    def test_unsupported_video_mime_fails_before_storage_access(self):
        with self.assertRaises(VideoMetadataError):
            extract_video_metadata(
                self.storage,
                "clip.avi",
                expected_size=1,
                max_size=10,
                content_type="video/x-msvideo",
            )
        self.storage.open_file.assert_not_called()
        self.assertIsNone(self.storage.create_download_url)
