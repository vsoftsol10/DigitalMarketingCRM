import tempfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from PIL import Image

from apps.posts.facebook_image_optimization import (
    DOWNLOAD_CHUNK_BYTES,
    TEMP_DIRECTORY_PREFIX,
    TEMP_ROOT_NAME,
    FacebookImageOptimizationError,
    facebook_image_needs_optimization,
    optimized_facebook_image,
)
from apps.posts.models import PostMediaStorageProvider


class _TrackedStream:
    def __init__(self, content):
        self._stream = BytesIO(content)
        self.read_sizes = []
        self.closed = False

    def read(self, amount=-1):
        self.read_sizes.append(amount)
        return self._stream.read(amount)

    def close(self):
        self.closed = True
        self._stream.close()


class _ImageAccess:
    def __init__(self, content, size=None):
        self.size = len(content) if size is None else size
        self.stream = _TrackedStream(content)

    def open(self, mode="rb"):
        return self.stream

    def close(self):
        self.stream.close()


def _image_bytes(image_format="JPEG", size=(160, 120), *, color=(80, 120, 180), exif=None):
    image = Image.new("RGBA" if image_format == "PNG" else "RGB", size, color)
    output = BytesIO()
    options = {"exif": exif} if exif else {}
    image.save(output, format=image_format, **options)
    image.close()
    return output.getvalue()


@contextmanager
def _access_for(content, *, stored_size=None):
    access = _ImageAccess(content, stored_size)
    with patch(
        "apps.posts.facebook_image_optimization.PostMediaAccess",
        return_value=access,
    ):
        yield access


@override_settings(
    MEDIA_UPLOAD_MAX_IMAGE_BYTES=100_000_000,
    FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES=9_000_000,
)
class FacebookImageOptimizationTests(SimpleTestCase):
    def make_media(self, *, mime_type="image/jpeg", provider=PostMediaStorageProvider.R2):
        return SimpleNamespace(
            storage_provider=provider,
            mime_type=mime_type,
            original_filename="original-image.jpg",
        )

    def test_small_supported_r2_jpeg_keeps_original_publication_path(self):
        media = self.make_media()
        self.assertFalse(facebook_image_needs_optimization(media, 8_500_000))

    def test_oversized_or_unsupported_r2_images_need_optimization(self):
        self.assertTrue(
            facebook_image_needs_optimization(self.make_media(), 9_000_001)
        )
        self.assertTrue(
            facebook_image_needs_optimization(
                self.make_media(mime_type="image/webp"),
                1_000_000,
            )
        )

    def test_cloudinary_media_is_not_routed_through_r2_optimization(self):
        media = self.make_media(provider=PostMediaStorageProvider.CLOUDINARY)
        self.assertFalse(facebook_image_needs_optimization(media, 50_000_000))

    def test_jpeg_derivative_is_valid_and_preserves_dimensions_when_possible(self):
        content = _image_bytes(size=(640, 480))
        media = self.make_media()
        with _access_for(content):
            with optimized_facebook_image(media) as optimized:
                self.assertLessEqual(optimized.size, 9_000_000)
                self.assertEqual((optimized.width, optimized.height), (640, 480))
                self.assertEqual(optimized.content_type, "image/jpeg")
                self.assertEqual(optimized.filename, "facebook-optimized.jpg")
                with Image.open(optimized.file) as result:
                    self.assertEqual(result.format, "JPEG")
                    self.assertEqual(result.size, (640, 480))

    def test_quality_reduction_is_attempted_before_resize(self):
        source = Image.effect_noise((640, 480), 90).convert("RGB")
        buffer = BytesIO()
        source.save(buffer, format="JPEG", quality=98)
        source.close()
        content = buffer.getvalue()

        with _access_for(content):
            with optimized_facebook_image(
                self.make_media(),
                max_output_bytes=250_000,
            ) as optimized:
                self.assertLessEqual(optimized.size, 250_000)
                self.assertEqual((optimized.width, optimized.height), (640, 480))

    def test_resize_fallback_stays_within_the_output_limit(self):
        source = Image.effect_noise((1200, 900), 100).convert("RGB")
        buffer = BytesIO()
        source.save(buffer, format="JPEG", quality=98)
        source.close()
        content = buffer.getvalue()

        with _access_for(content):
            with optimized_facebook_image(
                self.make_media(),
                max_output_bytes=50_000,
            ) as optimized:
                self.assertLessEqual(optimized.size, 50_000)
                self.assertLess(optimized.width, 1200)
                self.assertLess(optimized.height, 900)

    def test_exif_orientation_is_applied_to_the_derivative(self):
        exif = Image.Exif()
        exif[274] = 6
        content = _image_bytes(size=(80, 40), exif=exif)
        with _access_for(content):
            with optimized_facebook_image(self.make_media()) as optimized:
                self.assertEqual((optimized.width, optimized.height), (40, 80))

    def test_transparent_pixels_are_composited_on_white(self):
        image = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        image.paste((220, 20, 20, 255), (40, 40, 60, 60))
        output = BytesIO()
        image.save(output, format="PNG")
        image.close()

        with _access_for(output.getvalue()):
            with optimized_facebook_image(
                self.make_media(mime_type="image/png"),
            ) as optimized:
                with Image.open(optimized.file) as result:
                    result.load()
                    self.assertGreaterEqual(result.getpixel((0, 0))[0], 245)
                    self.assertGreaterEqual(result.getpixel((0, 0))[1], 245)
                    self.assertGreaterEqual(result.getpixel((0, 0))[2], 245)
                    self.assertGreater(result.getpixel((50, 50))[0], 150)

    def test_corrupt_and_unsupported_formats_fail_safely(self):
        for content, mime_type in (
            (b"not an image", "image/jpeg"),
            (_image_bytes("BMP"), "image/png"),
        ):
            with self.subTest(mime_type=mime_type), _access_for(content):
                with self.assertRaises(FacebookImageOptimizationError):
                    with optimized_facebook_image(
                        self.make_media(mime_type=mime_type),
                    ):
                        self.fail("Invalid image data must not be yielded.")

    def test_animated_images_fail_safely(self):
        first = Image.new("RGB", (20, 20), "red")
        second = Image.new("RGB", (20, 20), "blue")
        output = BytesIO()
        first.save(output, format="GIF", save_all=True, append_images=[second])
        first.close()
        second.close()
        media = self.make_media(mime_type="image/gif")

        with _access_for(output.getvalue()):
            with self.assertRaises(FacebookImageOptimizationError):
                with optimized_facebook_image(media):
                    self.fail("Animated image data must not be yielded.")

    def test_decompression_bomb_warning_is_rejected(self):
        content = _image_bytes(size=(32, 32))
        with (
            _access_for(content),
            patch("apps.posts.facebook_image_optimization.Image.MAX_IMAGE_PIXELS", 100),
        ):
            with self.assertRaisesRegex(
                FacebookImageOptimizationError,
                "safe decoding limit",
            ):
                with optimized_facebook_image(self.make_media()):
                    self.fail("Unsafe image data must not be yielded.")

    def test_configured_pixel_limit_is_enforced_before_full_decode(self):
        content = _image_bytes(size=(32, 32))
        with (
            _access_for(content),
            override_settings(FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS=100),
        ):
            with self.assertRaisesRegex(
                FacebookImageOptimizationError,
                "configured safe processing limit",
            ):
                with optimized_facebook_image(self.make_media()):
                    self.fail("Images over the processing pixel cap must be rejected.")

    def test_download_uses_bounded_chunks_and_cleans_temporary_files(self):
        content = _image_bytes(size=(300, 200))
        root = Path(tempfile.gettempdir()) / TEMP_ROOT_NAME
        with _access_for(content) as access:
            with optimized_facebook_image(self.make_media()) as optimized:
                temporary_file = Path(optimized.file.name)
                self.assertTrue(temporary_file.exists())
                self.assertTrue(all(0 < amount <= DOWNLOAD_CHUNK_BYTES for amount in access.stream.read_sizes))
            self.assertFalse(temporary_file.exists())
            self.assertTrue(access.stream.closed)
        if root.exists():
            self.assertFalse(
                any(path.name.startswith(TEMP_DIRECTORY_PREFIX) for path in root.iterdir())
            )

    def test_size_mismatch_fails_and_temporary_directory_is_cleaned(self):
        content = _image_bytes()
        root = Path(tempfile.gettempdir()) / TEMP_ROOT_NAME
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        existing = {
            path.name for path in root.iterdir()
            if path.name.startswith(TEMP_DIRECTORY_PREFIX)
        }
        with _access_for(content, stored_size=len(content) + 1):
            with self.assertRaisesRegex(
                FacebookImageOptimizationError,
                "does not match its verified metadata",
            ):
                with optimized_facebook_image(self.make_media()):
                    self.fail("A mismatched source size must not be yielded.")
        remaining = {
            path.name for path in root.iterdir()
            if path.name.startswith(TEMP_DIRECTORY_PREFIX)
        }
        self.assertEqual(remaining, existing)
