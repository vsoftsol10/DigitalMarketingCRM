import warnings
from io import BytesIO

from PIL import Image, ImageOps
from rest_framework.exceptions import ValidationError

from apps.common.media_storage.exceptions import MediaStorageError
from apps.common.media_storage.validation import media_signature_matches

from .serializers import PROFILE_IMAGE_MAX_BYTES


# Bound decoded work as well as compressed bytes, including animated images.
MAX_DECODED_PIXELS = 25_000_000
MAX_IMAGE_FRAMES = 100
IMAGE_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}


class BoundedImageBuffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > PROFILE_IMAGE_MAX_BYTES:
            raise ValueError("Sanitized image exceeds the size limit.")
        return super().write(data)


def sanitize_profile_image(data, content_type):
    frames = []
    durations = []
    output = BoundedImageBuffer()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            data.seek(0)
            with Image.open(data) as image:
                if image.format != IMAGE_FORMATS[content_type]:
                    raise ValidationError("The image does not match its declared type.")
                if image.width * image.height > MAX_DECODED_PIXELS:
                    raise ValidationError("The profile image dimensions are too large.")
                image.verify()
            data.seek(0)
            with Image.open(data) as image:
                count = getattr(image, "n_frames", 1)
                if count > MAX_IMAGE_FRAMES:
                    raise ValidationError("The profile image has too many frames.")
                loop = max(0, min(int(image.info.get("loop", 0)), 65535))
                pixels = 0
                for index in range(count):
                    image.seek(index)
                    pixels += image.width * image.height
                    if pixels > MAX_DECODED_PIXELS:
                        raise ValidationError("The profile image dimensions are too large.")
                    durations.append(max(1, min(int(image.info.get("duration", 100)), 60000)))
                    with ImageOps.exif_transpose(image) as oriented:
                        has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                        frame = oriented.convert("RGBA" if has_alpha else "RGB")
                    # Pillow copies info during conversion. Drop it before encoding.
                    frame.info.clear()
                    frames.append(frame)
            fmt = IMAGE_FORMATS[content_type]
            options = {}
            if fmt == "JPEG":
                options.update(quality=90, optimize=True, exif=b"")
            elif fmt == "PNG":
                options.update(compress_level=6)
            else:
                options.update(quality=90, exif=b"")
            if len(frames) > 1:
                options.update(save_all=True, append_images=frames[1:], duration=durations, loop=loop)
            frames[0].save(output, format=fmt, **options)
        output.seek(0)
        return output
    except (OSError, ValueError, TypeError, OverflowError, SyntaxError, EOFError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        output.close()
        raise ValidationError("The image could not be safely decoded or re-encoded within 5 MiB.") from None
    finally:
        for frame in frames:
            frame.close()


def read_verified_profile_image(storage, session):
    metadata = storage.get_metadata(session.object_key)
    if metadata.size != session.expected_size or not 0 < metadata.size <= PROFILE_IMAGE_MAX_BYTES:
        raise ValidationError("The uploaded image size does not match the session.")
    if (metadata.content_type or "").lower() != session.content_type:
        raise ValidationError("The uploaded image type does not match the session.")

    # Read one bounded snapshot before sanitizing it.
    data = BytesIO()
    with storage.open_file(session.object_key) as reader:
        if reader.size != session.expected_size or (reader.content_type or "").lower() != session.content_type:
            raise ValidationError("The uploaded image changed during verification.")
        try:
            while data.tell() <= session.expected_size:
                chunk = reader.stream.read(min(64 * 1024, session.expected_size + 1 - data.tell()))
                if not chunk:
                    break
                data.write(chunk)
        except Exception as exc:
            raise MediaStorageError("R2 profile image read failed.") from exc
    if data.tell() != session.expected_size:
        raise ValidationError("The uploaded image could not be read completely.")
    if not media_signature_matches(session.content_type, data.getvalue()[:16]):
        raise ValidationError("The uploaded file is not a valid supported image.")

    with data:
        return sanitize_profile_image(data, session.content_type)
