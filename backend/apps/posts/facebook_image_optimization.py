"""Bounded, Facebook-only image derivatives for Page Photos publishing."""

import shutil
import tempfile
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from PIL import Image, ImageOps

from .media_access import PostMediaAccess
from .models import PostMediaStorageProvider


DOWNLOAD_CHUNK_BYTES = 1024 * 1024
JPEG_QUALITY_STEPS = (94, 90, 86, 82, 78, 74, 70, 66, 62, 58)
RESIZE_FACTOR = 0.9
MINIMUM_LONG_EDGE = 320
TRANSPARENCY_BACKGROUND_RGB = (255, 255, 255)
SUPPORTED_FACEBOOK_SOURCE_MIMES = {"image/jpeg", "image/png"}
SUPPORTED_DECODED_FORMATS = {"JPEG", "PNG", "WEBP"}
TEMP_ROOT_NAME = "dmcrm-facebook-image-optimization"
TEMP_DIRECTORY_PREFIX = "job-"
STALE_TEMP_DIRECTORY_SECONDS = 24 * 60 * 60


class FacebookImageOptimizationError(Exception):
    """The original media could not be safely optimized for Facebook."""


class _OutputLimitExceeded(Exception):
    """Abort JPEG encoding as soon as its configured byte limit is crossed."""


@dataclass(frozen=True)
class OptimizedFacebookImage:
    file: object
    size: int
    width: int
    height: int
    content_type: str = "image/jpeg"
    filename: str = "facebook-optimized.jpg"


class _LimitedOutput:
    """File wrapper that enforces an output cap during Pillow encoding."""

    def __init__(self, stream, max_bytes):
        self._stream = stream
        self._max_bytes = max_bytes
        self._largest_position = 0

    def write(self, data):
        position = self._stream.tell()
        next_position = position + len(data)
        if max(self._largest_position, next_position) > self._max_bytes:
            raise _OutputLimitExceeded
        written = self._stream.write(data)
        self._largest_position = max(self._largest_position, position + written)
        return written

    def tell(self):
        return self._stream.tell()

    def seek(self, *args):
        return self._stream.seek(*args)

    def flush(self):
        return self._stream.flush()


def facebook_image_needs_optimization(media, source_size):
    """Return whether an R2 image needs a Facebook-compatible derivative."""

    if getattr(media, "storage_provider", None) != PostMediaStorageProvider.R2:
        return False
    if not isinstance(source_size, int) or isinstance(source_size, bool):
        return True
    if source_size > settings.FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES:
        return True
    content_type = str(getattr(media, "mime_type", "") or "").lower()
    return content_type not in SUPPORTED_FACEBOOK_SOURCE_MIMES


def _temporary_root():
    root = Path(tempfile.gettempdir()) / TEMP_ROOT_NAME
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _remove_stale_work_directories(root)
    return root


def _remove_stale_work_directories(root, *, now=None):
    """Remove only old, owned job directories after worker process crashes."""

    now = now or datetime.now(timezone.utc).timestamp()
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if (
            not entry.name.startswith(TEMP_DIRECTORY_PREFIX)
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            continue
        try:
            modified_at = entry.stat(follow_symlinks=False).st_mtime
            if now - modified_at >= STALE_TEMP_DIRECTORY_SECONDS:
                shutil.rmtree(entry)
        except OSError:
            # Cleanup is best effort; the active publish operation must still
            # report its own processing or Meta upload errors accurately.
            continue


def _copy_source_to_disk(stream, destination, *, expected_size, maximum_size):
    if expected_size is not None and expected_size > maximum_size:
        raise FacebookImageOptimizationError(
            "The source image exceeds the configured media upload limit."
        )
    source_budget = expected_size if expected_size is not None else maximum_size
    actual_size = 0
    with destination.open("wb") as output:
        while True:
            chunk = stream.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            if len(chunk) > DOWNLOAD_CHUNK_BYTES:
                raise FacebookImageOptimizationError(
                    "The source image stream returned an invalid chunk."
                )
            actual_size += len(chunk)
            if actual_size > maximum_size:
                raise FacebookImageOptimizationError(
                    "The source image exceeds the configured media upload limit."
                )
            bytes_already_on_disk = actual_size - len(chunk)
            remaining_source_budget = max(
                0,
                source_budget - bytes_already_on_disk,
            )
            required_free_space = (
                remaining_source_budget
                + settings.FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES
                + 16 * 1024 * 1024
            )
            if shutil.disk_usage(destination.parent).free < required_free_space:
                raise FacebookImageOptimizationError(
                    "There is not enough temporary storage to optimize this image safely."
                )
            output.write(chunk)
    if expected_size is not None and actual_size != expected_size:
        raise FacebookImageOptimizationError(
            "The source image size does not match its verified metadata."
        )
    if actual_size < 1:
        raise FacebookImageOptimizationError("The source image is empty.")
    return actual_size


def _encode_jpeg(image, output_path, *, max_bytes, quality, icc_profile):
    output_path.unlink(missing_ok=True)
    if shutil.disk_usage(output_path.parent).free < max_bytes + 16 * 1024 * 1024:
        raise FacebookImageOptimizationError(
            "There is not enough temporary storage to encode this image safely."
        )
    try:
        with output_path.open("w+b") as output:
            limited_output = _LimitedOutput(output, max_bytes)
            image.save(
                limited_output,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
                exif=b"",
                icc_profile=icc_profile,
            )
            limited_output.flush()
    except _OutputLimitExceeded:
        output_path.unlink(missing_ok=True)
        return False
    return output_path.stat().st_size <= max_bytes


def _save_with_progressive_quality(image, output_path, *, max_bytes, icc_profile):
    for quality in JPEG_QUALITY_STEPS:
        if _encode_jpeg(
            image,
            output_path,
            max_bytes=max_bytes,
            quality=quality,
            icc_profile=icc_profile,
        ):
            return image
    return None


def _encode_with_resize_fallback(image, output_path, *, max_bytes, icc_profile):
    """Reduce quality at original size first, then progressively resize."""

    saved_image = _save_with_progressive_quality(
        image,
        output_path,
        max_bytes=max_bytes,
        icc_profile=icc_profile,
    )
    if saved_image is not None:
        return saved_image

    width, height = image.size
    scale = RESIZE_FACTOR
    while max(width, height) > MINIMUM_LONG_EDGE:
        resized_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        if resized_size == image.size:
            break
        resized_image = image.resize(resized_size, Image.Resampling.LANCZOS)
        saved_image = _save_with_progressive_quality(
            resized_image,
            output_path,
            max_bytes=max_bytes,
            icc_profile=icc_profile,
        )
        if saved_image is not None:
            return resized_image
        resized_image.close()
        width, height = resized_size
        scale *= RESIZE_FACTOR

    output_path.unlink(missing_ok=True)
    raise FacebookImageOptimizationError(
        "The image could not be encoded within Facebook's configured size limit."
    )


def _prepare_rgb_image(image):
    has_transparency = "A" in image.getbands() or "transparency" in image.info
    if not has_transparency:
        return image if image.mode == "RGB" else image.convert("RGB")

    rgba = image.convert("RGBA")
    background = Image.new(
        "RGB",
        rgba.size,
        TRANSPARENCY_BACKGROUND_RGB,
    )
    try:
        background.paste(rgba, mask=rgba.getchannel("A"))
    finally:
        rgba.close()
    return background


@contextmanager
def optimized_facebook_image(media, *, max_output_bytes=None):
    """Yield a disk-backed JPEG derivative without changing the stored media.

    Transparent pixels are composited onto white. EXIF orientation is applied,
    while EXIF metadata is omitted from the derivative.
    """

    max_output_bytes = (
        max_output_bytes
        if max_output_bytes is not None
        else settings.FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES
    )
    if (
        not isinstance(max_output_bytes, int)
        or isinstance(max_output_bytes, bool)
        or not 1 <= max_output_bytes <= 9_000_000
    ):
        raise FacebookImageOptimizationError(
            "The configured Facebook image output limit is invalid."
        )

    with tempfile.TemporaryDirectory(
        prefix=TEMP_DIRECTORY_PREFIX,
        dir=_temporary_root(),
    ) as directory:
        source_path = Path(directory) / "original-source"
        output_path = Path(directory) / "facebook-optimized.jpg"
        access = PostMediaAccess(media)
        expected_size = access.size
        stream = None
        try:
            stream = access.open("rb")
            _copy_source_to_disk(
                stream,
                source_path,
                expected_size=expected_size,
                maximum_size=settings.MEDIA_UPLOAD_MAX_IMAGE_BYTES,
            )
        except FacebookImageOptimizationError:
            raise
        except Exception as exc:
            raise FacebookImageOptimizationError(
                "The original image could not be read from media storage."
            ) from exc
        finally:
            access.close()

        declared_type = str(getattr(media, "mime_type", "") or "").lower()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(source_path) as source_image:
                    detected_format = source_image.format
                    if (
                        getattr(source_image, "is_animated", False)
                        or getattr(source_image, "n_frames", 1) > 1
                    ):
                        raise FacebookImageOptimizationError(
                            "Animated images cannot be optimized for Facebook Page Photos."
                        )
                    if detected_format not in SUPPORTED_DECODED_FORMATS:
                        raise FacebookImageOptimizationError(
                            "The uploaded image format is not supported for optimization."
                        )
                    expected_formats = {
                        "image/jpeg": {"JPEG"},
                        "image/jpg": {"JPEG"},
                        "image/png": {"PNG"},
                        "image/webp": {"WEBP"},
                    }
                    if (
                        declared_type in expected_formats
                        and detected_format not in expected_formats[declared_type]
                    ):
                        raise FacebookImageOptimizationError(
                            "The image content does not match its declared media type."
                        )
                    if source_image.width * source_image.height > (
                        settings.FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS
                    ):
                        raise FacebookImageOptimizationError(
                            "The image dimensions exceed the configured safe processing limit."
                        )
                    source_image.load()
                    oriented_image = ImageOps.exif_transpose(source_image)
                    try:
                        rgb_image = _prepare_rgb_image(oriented_image)
                        try:
                            optimized_image = _encode_with_resize_fallback(
                                rgb_image,
                                output_path,
                                max_bytes=max_output_bytes,
                                icc_profile=source_image.info.get("icc_profile"),
                            )
                            output_size = output_path.stat().st_size
                            if output_size > max_output_bytes:
                                raise FacebookImageOptimizationError(
                                    "The optimized image exceeds its configured size limit."
                                )
                            optimized_width, optimized_height = optimized_image.size
                            if optimized_image is not rgb_image:
                                optimized_image.close()
                        finally:
                            if rgb_image is not oriented_image:
                                rgb_image.close()
                    finally:
                        if oriented_image is not source_image:
                            oriented_image.close()
        except FacebookImageOptimizationError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise FacebookImageOptimizationError(
                "The image dimensions exceed the safe decoding limit."
            ) from exc
        except Exception as exc:
            raise FacebookImageOptimizationError(
                "The uploaded image is corrupt or cannot be safely decoded."
            ) from exc

        with output_path.open("rb") as optimized_file:
            yield OptimizedFacebookImage(
                file=optimized_file,
                size=output_size,
                width=optimized_width,
                height=optimized_height,
            )
