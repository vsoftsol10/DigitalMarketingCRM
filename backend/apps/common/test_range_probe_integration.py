import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.common.media_storage.video_metadata import extract_video_metadata


HAS_MEDIA_TOOLS = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class FakeR2RangeResponse:
    def __init__(self, content, total_size, start):
        self.status_code = 206
        self.headers = {
            "Content-Range": f"bytes {start}-{start + len(content) - 1}/{total_size}",
            "Content-Length": str(len(content)),
            "Content-Type": "video/mp4",
        }
        self._content = content
        self.close = Mock()

    def iter_content(self, chunk_size):
        for offset in range(0, len(self._content), chunk_size):
            yield self._content[offset : offset + chunk_size]


class FakeR2RangeStorage:
    def __init__(self, content):
        self.content = content
        self.range_requests = []
        self.open_file = Mock(side_effect=AssertionError("range path should not read full object"))

    def create_download_url(self, _key, *, expires_in):
        if not 1 <= expires_in <= 600:
            raise AssertionError("unexpected signed URL lifetime")
        return "https://r2.example.test/private-presigned-object"

    def ranged_get(self, _url, *, headers, **_kwargs):
        value = headers["Range"].removeprefix("bytes=")
        start_text, end_text = value.split("-", 1)
        start = int(start_text)
        end = min(int(end_text), len(self.content) - 1)
        self.range_requests.append((start, end))
        return FakeR2RangeResponse(
            self.content[start : end + 1], len(self.content), start
        )


@skipUnless(HAS_MEDIA_TOOLS, "FFmpeg and FFprobe are required for MP4 range integration tests")
class R2RangeProbeIntegrationTests(SimpleTestCase):
    databases = set()

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp_dir = tempfile.TemporaryDirectory(prefix="dmcrm-range-fixture-")
        cls.fixture_dir = Path(cls.temp_dir.name)
        cls.moov_front = cls.fixture_dir / "moov-front.mp4"
        cls.moov_end = cls.fixture_dir / "moov-end.mp4"
        for output, faststart in ((cls.moov_front, True), (cls.moov_end, False)):
            command = [
                shutil.which("ffmpeg"),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x120:r=25:d=1",
                "-an",
                "-c:v",
                "mpeg4",
                "-q:v",
                "10",
                "-y",
            ]
            if faststart:
                command.extend(["-movflags", "+faststart"])
            command.append(str(output))
            subprocess.run(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )

        # Extend the fast-start fixture with a valid large free atom. This
        # exercises a large object while keeping the indexed video up front.
        cls.large_mp4 = cls.fixture_dir / "large-moov-front.mp4"
        prefix = cls.moov_front.read_bytes()
        padding_bytes = 18 * 1024 * 1024
        cls.large_mp4.write_bytes(
            prefix + struct.pack(">I4s", padding_bytes + 8, b"free") + b"\0" * padding_bytes
        )

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()
        super().tearDownClass()

    @staticmethod
    def _moov_offset(content):
        offset = 0
        while offset + 8 <= len(content):
            size = struct.unpack(">I", content[offset : offset + 4])[0]
            atom_type = content[offset + 4 : offset + 8]
            header_size = 8
            if size == 1:
                size = struct.unpack(">Q", content[offset + 8 : offset + 16])[0]
                header_size = 16
            elif size == 0:
                size = len(content) - offset
            if atom_type == b"moov":
                return offset
            if size < header_size:
                break
            offset += size
        return None

    @staticmethod
    def _baseline(path):
        result = subprocess.run(
            [
                shutil.which("ffprobe"),
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate,duration:format=duration",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.stdout

    def _inspect_with_ranges(self, path):
        content = path.read_bytes()
        storage = FakeR2RangeStorage(content)
        with patch(
            "apps.common.media_storage.http_range.requests.get",
            side_effect=storage.ranged_get,
        ):
            metadata = extract_video_metadata(
                storage,
                "organizations/test/media/video.mp4",
                expected_size=len(content),
                max_size=len(content),
                content_type="video/mp4",
                probe_binary=shutil.which("ffprobe"),
            )
        return metadata, storage

    def test_mp4_with_moov_at_beginning_matches_local_ffprobe_without_full_read(self):
        content = self.moov_front.read_bytes()
        self.assertLess(self._moov_offset(content), 1024 * 1024)

        metadata, storage = self._inspect_with_ranges(self.moov_front)

        self.assertGreater(len(storage.range_requests), 0)
        self.assertLess(sum(end - start + 1 for start, end in storage.range_requests), len(content))
        storage.open_file.assert_not_called()
        self.assertEqual(metadata["width"], 160)
        self.assertEqual(metadata["height"], 120)
        self.assertGreater(metadata["duration"], 0)
        self.assertEqual(metadata["frame_rate"], 25)

    def test_mp4_with_moov_at_end_is_inspected_or_safely_falls_back(self):
        content = self.moov_end.read_bytes()
        self.assertGreater(self._moov_offset(content), len(content) // 2)

        metadata, _storage = self._inspect_with_ranges(self.moov_end)

        self.assertEqual(metadata["width"], 160)
        self.assertEqual(metadata["height"], 120)
        self.assertGreater(metadata["duration"], 0)
        self.assertEqual(metadata["frame_rate"], 25)

    def test_large_mp4_does_not_read_full_object_when_moov_is_at_beginning(self):
        content = self.large_mp4.read_bytes()
        storage = FakeR2RangeStorage(content)
        with patch(
            "apps.common.media_storage.http_range.requests.get",
            side_effect=storage.ranged_get,
        ):
            metadata = extract_video_metadata(
                storage,
                "organizations/test/media/large.mp4",
                expected_size=len(content),
                max_size=len(content),
                content_type="video/mp4",
                probe_binary=shutil.which("ffprobe"),
            )

        retrieved = sum(end - start + 1 for start, end in storage.range_requests)
        self.assertLess(retrieved, len(content))
        self.assertLessEqual(retrieved, 16 * 1024 * 1024)
        storage.open_file.assert_not_called()
        self.assertEqual(metadata["width"], 160)
        self.assertEqual(metadata["height"], 120)
