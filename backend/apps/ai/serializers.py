import io
import json
import re
import tempfile
import warnings

from django.conf import settings
from PIL import Image, ImageOps
from rest_framework import serializers


_IMAGE_FORMATS = {
    "image/jpeg": "JPEG",
    "image/jpg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}
_MAX_PREVIOUS_RESULT_BYTES = 64 * 1024
_HASHTAG_PATTERN = re.compile(r"^#[^\s#]{1,99}$", re.UNICODE)
_POSTER_CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
_MAX_CAROUSEL_IMAGES = 10
_MAX_CAROUSEL_RAW_BYTES = 300 * 1024 * 1024
_MAX_CAROUSEL_NORMALIZED_BYTES = 144 * 1024 * 1024


def _configured_image_limit_message(*, processed=False):
    limit_bytes = (
        settings.AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES
        if processed
        else settings.AI_CAPTION_MAX_RAW_IMAGE_BYTES
    )
    limit_mib = limit_bytes / (1024 * 1024)
    stage = "processed AI reference image" if processed else "AI reference image"
    return (
        f"The {stage} exceeds the configured upload limit "
        f"of {limit_mib:g} MiB."
    )


class _NormalizedImageTooLarge(Exception):
    """Stop image encoding as soon as its bounded output limit is reached."""


class _LimitedNormalizedImageOutput:
    """Spool normalized output and reject writes beyond the configured cap."""

    _MEMORY_SPOOL_THRESHOLD = 1024 * 1024

    def __init__(self, max_bytes):
        self._max_bytes = max_bytes
        self._size = 0
        self._stream = tempfile.SpooledTemporaryFile(
            max_size=max(1, min(max_bytes, self._MEMORY_SPOOL_THRESHOLD)),
            mode="w+b",
        )

    def write(self, data):
        position = self._stream.tell()
        if max(self._size, position + len(data)) > self._max_bytes:
            raise _NormalizedImageTooLarge
        written = self._stream.write(data)
        self._size = max(self._size, position + written)
        return written

    def seek(self, *args):
        return self._stream.seek(*args)

    def tell(self):
        return self._stream.tell()

    def flush(self):
        return self._stream.flush()

    def read(self, *args):
        return self._stream.read(*args)

    def close(self):
        self._stream.close()

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class AICaptionChatMessageSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=("user", "assistant"))
    content = serializers.CharField(
        allow_blank=False,
        max_length=settings.AI_CAPTION_MAX_MESSAGE_LENGTH,
        trim_whitespace=True,
    )


class ConversationHistoryField(serializers.Field):
    """Parse and validate a bounded JSON message list from multipart input."""

    default_error_messages = {
        "invalid_json": "Conversation history must be a valid JSON array.",
        "invalid_list": "Conversation history must be a JSON array.",
        "too_many": "Conversation history is too long. Start a new chat.",
    }

    def to_internal_value(self, data):
        if data in (None, ""):
            return []

        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError(
                    self.error_messages["invalid_json"],
                    code="invalid_json",
                ) from exc

        if not isinstance(data, list):
            raise serializers.ValidationError(
                self.error_messages["invalid_list"],
                code="invalid_list",
            )

        if len(data) > settings.AI_CAPTION_MAX_HISTORY_MESSAGES:
            raise serializers.ValidationError(
                self.error_messages["too_many"],
                code="too_many",
            )

        message_serializer = AICaptionChatMessageSerializer(data=data, many=True)
        message_serializer.is_valid(raise_exception=True)
        return message_serializer.validated_data

    def to_representation(self, value):
        return value


class AICaptionInformationItemSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=100, trim_whitespace=True)
    value = serializers.CharField(max_length=500, trim_whitespace=False)
    source = serializers.ChoiceField(choices=("poster", "prompt"))

    def validate(self, attrs):
        if not attrs["label"].strip() or not attrs["value"].strip():
            raise serializers.ValidationError("Dynamic information labels and values cannot be blank.")
        return attrs


class AICaptionInformationSectionSerializer(serializers.Serializer):
    heading = serializers.CharField(max_length=100, trim_whitespace=True)
    items = AICaptionInformationItemSerializer(many=True, max_length=20)

    def validate_heading(self, value):
        if not value.strip():
            raise serializers.ValidationError("Dynamic information section headings cannot be blank.")
        return value


class AICaptionExtractedInfoSerializer(serializers.Serializer):
    category = serializers.CharField(required=False, default="other", max_length=100)
    sections = AICaptionInformationSectionSerializer(required=False, many=True, default=list, max_length=12)
    brand = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    product_or_service = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    price = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    features = serializers.ListField(child=serializers.CharField(max_length=500, allow_blank=True, trim_whitespace=False), required=False, default=list, max_length=20)
    offers = serializers.ListField(child=serializers.CharField(max_length=500, allow_blank=True, trim_whitespace=False), required=False, default=list, max_length=20)
    address = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    contact = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    dates = serializers.ListField(child=serializers.CharField(max_length=500, allow_blank=True, trim_whitespace=False), required=False, default=list, max_length=20)
    event_venue = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)
    offer_validity = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=500, default=None, trim_whitespace=False)

    def validate_category(self, value):
        if not _POSTER_CATEGORY_PATTERN.fullmatch(value):
            raise serializers.ValidationError("Poster category must be a lowercase identifier.")
        return value

    def validate(self, attrs):
        items = [item for section in attrs.get("sections", []) for item in section["items"]]
        if len(items) > 60:
            raise serializers.ValidationError("Too many dynamic information items.")
        seen = set()
        for item in items:
            identity = (item["label"].casefold(), item["value"].strip().casefold())
            if identity in seen:
                raise serializers.ValidationError("Dynamic information contains a duplicate item.")
            seen.add(identity)
        return attrs

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise serializers.ValidationError(
                    "Previous result contains unsupported fields."
                )
        return super().to_internal_value(data)


class AICaptionPreviousResultSerializer(serializers.Serializer):
    caption = serializers.CharField(allow_blank=False, max_length=2200, trim_whitespace=False)
    hashtags = serializers.ListField(
        child=serializers.CharField(allow_blank=False, max_length=100, trim_whitespace=False),
        min_length=1,
        max_length=settings.AI_CAPTION_MAX_HASHTAGS,
    )
    extracted_info = AICaptionExtractedInfoSerializer()
    warnings = serializers.ListField(
        child=serializers.CharField(max_length=500, allow_blank=True, trim_whitespace=False), required=False, default=list, max_length=20
    )
    hashtag_count = serializers.IntegerField(
        min_value=1, max_value=settings.AI_CAPTION_MAX_HASHTAGS
    )

    def validate(self, attrs):
        unknown = set(self.initial_data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError("Previous result contains unsupported fields.")
        if len(attrs["hashtags"]) != attrs["hashtag_count"]:
            raise serializers.ValidationError("Previous result hashtag count is invalid.")
        if len(f"{attrs['caption']}\n\n{' '.join(attrs['hashtags'])}") > 2200:
            raise serializers.ValidationError("Previous result exceeds the caption limit.")
        if any(not _HASHTAG_PATTERN.fullmatch(tag) for tag in attrs["hashtags"]):
            raise serializers.ValidationError("Previous result hashtags are invalid.")
        if len({tag.casefold() for tag in attrs["hashtags"]}) != len(attrs["hashtags"]):
            raise serializers.ValidationError("Previous result hashtags must be unique.")
        return attrs

    def validate_caption(self, value):
        if not value.strip() or value != value.strip():
            raise serializers.ValidationError("Previous result caption is invalid.")
        return value


class PreviousResultField(serializers.Field):
    """Parse a small, bounded structured result included with a follow-up."""

    def to_internal_value(self, data):
        if isinstance(data, str):
            try:
                raw = data.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise serializers.ValidationError(
                    "Previous result must be valid UTF-8 JSON."
                ) from exc
            if len(raw) > _MAX_PREVIOUS_RESULT_BYTES:
                raise serializers.ValidationError("Previous result is too large.")
            try:
                data = json.loads(data)
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError("Previous result must be valid JSON.") from exc
        elif isinstance(data, dict):
            try:
                raw = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError("Previous result must be valid JSON.") from exc
            if len(raw) > _MAX_PREVIOUS_RESULT_BYTES:
                raise serializers.ValidationError("Previous result is too large.")
        else:
            raise serializers.ValidationError("Previous result must be a JSON object.")

        if not isinstance(data, dict):
            raise serializers.ValidationError("Previous result must be a JSON object.")
        result_serializer = AICaptionPreviousResultSerializer(data=data)
        result_serializer.is_valid(raise_exception=True)
        return result_serializer.validated_data

    def to_representation(self, value):
        return value


class AICaptionGenerateSerializer(serializers.Serializer):
    """
    Validate AI caption generation requests.
    """

    prompt = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
    )

    tone = serializers.ChoiceField(
        choices=[
            "PROFESSIONAL",
            "FRIENDLY",
            "CASUAL",
            "PROMOTIONAL",
            "FUNNY",
            "INSPIRATIONAL",
        ],
    )

    length = serializers.ChoiceField(
        choices=[
            "SHORT",
            "MEDIUM",
            "LONG",
        ],
    )

    include_emoji = serializers.BooleanField(
        default=True,
    )

    include_hashtags = serializers.BooleanField(
        default=True,
    )

    include_cta = serializers.BooleanField(
        default=True,
    )


class AICaptionChatSerializer(serializers.Serializer):
    """Validate one stateless, image-aware caption chat turn.

    Clients should send the effective hashtag_count on every turn. If omitted,
    each request uses five; free-text count requests are never inferred.
    """

    image = serializers.FileField(required=False, allow_empty_file=False)
    images = serializers.ListField(
        child=serializers.FileField(allow_empty_file=False),
        required=False,
        allow_empty=False,
        max_length=_MAX_CAROUSEL_IMAGES,
    )
    message = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=settings.AI_CAPTION_MAX_MESSAGE_LENGTH,
        trim_whitespace=True,
    )
    messages = ConversationHistoryField(required=False, default=list)
    previous_result = PreviousResultField(required=False)
    hashtag_count = serializers.IntegerField(
        required=False,
        default=5,
        min_value=1,
        max_value=settings.AI_CAPTION_MAX_HASHTAGS,
        help_text=(
            "Effective hashtag count for this turn. Omission defaults to five; "
            "send the prior value again to preserve it on a follow-up."
        ),
    )

    def _normalize_image_file(self, uploaded_file):
        declared_type = str(
            getattr(uploaded_file, "content_type", "") or ""
        ).lower().strip()
        expected_format = _IMAGE_FORMATS.get(declared_type)
        if not expected_format:
            raise serializers.ValidationError(
                "Upload a JPEG, PNG, or WEBP image."
            )

        if uploaded_file.size > settings.AI_CAPTION_MAX_RAW_IMAGE_BYTES:
            raise serializers.ValidationError(
                _configured_image_limit_message()
            )

        try:
            uploaded_file.seek(0)
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(uploaded_file) as image:
                    actual_format = image.format
                    width, height = image.size

                    if actual_format != expected_format:
                        raise serializers.ValidationError(
                            "The image content does not match its declared format."
                        )
                    if (
                        width < 1
                        or height < 1
                        or width > settings.AI_CAPTION_MAX_IMAGE_DIMENSION
                        or height > settings.AI_CAPTION_MAX_IMAGE_DIMENSION
                        or width * height > settings.AI_CAPTION_MAX_IMAGE_PIXELS
                    ):
                        raise serializers.ValidationError(
                            "The image dimensions exceed the supported limit."
                        )
                    if (
                        getattr(image, "is_animated", False)
                        or getattr(image, "n_frames", 1) > 1
                    ):
                        raise serializers.ValidationError(
                            "Animated images are not supported. Upload a static JPEG, PNG, or WEBP image."
                        )

                    image.verify()

                uploaded_file.seek(0)
                with Image.open(uploaded_file) as decoded_image:
                    decoded_image.load()
                    normalized_image = ImageOps.exif_transpose(decoded_image)
                    try:
                        with _LimitedNormalizedImageOutput(
                            settings.AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES
                        ) as output:
                            if actual_format == "JPEG":
                                rgb_image = (
                                    normalized_image
                                    if normalized_image.mode == "RGB"
                                    else normalized_image.convert("RGB")
                                )
                                try:
                                    rgb_image.save(
                                        output,
                                        format="JPEG",
                                        quality=90,
                                        optimize=True,
                                        exif=b"",
                                    )
                                finally:
                                    if rgb_image is not normalized_image:
                                        rgb_image.close()
                            elif actual_format == "PNG":
                                normalized_image.save(
                                    output,
                                    format="PNG",
                                    optimize=True,
                                    exif=b"",
                                )
                            else:
                                normalized_image.save(
                                    output,
                                    format="WEBP",
                                    quality=90,
                                    method=4,
                                    exif=b"",
                                )

                            output.seek(0)
                            normalized_bytes = output.read()
                    finally:
                        if normalized_image is not decoded_image:
                            normalized_image.close()

            if (
                len(normalized_bytes)
                > settings.AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES
            ):
                raise serializers.ValidationError(
                    _configured_image_limit_message(processed=True)
                )

        except _NormalizedImageTooLarge as exc:
            raise serializers.ValidationError(
                _configured_image_limit_message(processed=True)
            ) from exc
        except serializers.ValidationError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise serializers.ValidationError(
                "The image dimensions exceed the supported limit."
            ) from exc
        except Exception as exc:
            raise serializers.ValidationError(
                "Upload a valid, readable JPEG, PNG, or WEBP image."
            ) from exc
        finally:
            uploaded_file.seek(0)

        return {
            "image_bytes": normalized_bytes,
            "image_mime_type": {
                "JPEG": "image/jpeg",
                "PNG": "image/png",
                "WEBP": "image/webp",
            }[actual_format],
        }

    def validate_image(self, uploaded_file):
        normalized_image = self._normalize_image_file(uploaded_file)
        self._normalized_image_bytes = normalized_image["image_bytes"]
        self._image_mime_type = normalized_image["image_mime_type"]
        return uploaded_file

    def validate_images(self, uploaded_files):
        if len(uploaded_files) > _MAX_CAROUSEL_IMAGES:
            raise serializers.ValidationError(
                f"Upload no more than {_MAX_CAROUSEL_IMAGES} carousel images."
            )

        raw_total = sum(uploaded_file.size for uploaded_file in uploaded_files)
        if raw_total > _MAX_CAROUSEL_RAW_BYTES:
            limit_mib = _MAX_CAROUSEL_RAW_BYTES / (1024 * 1024)
            raise serializers.ValidationError(
                f"The combined carousel images exceed the configured upload limit of {limit_mib:g} MiB."
            )

        normalized_images = []
        normalized_total = 0
        # Decode and normalize serially so peak image memory is bounded by one
        # decoded source image at a time.
        for index, uploaded_file in enumerate(uploaded_files):
            try:
                normalized_image = self._normalize_image_file(uploaded_file)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({index: exc.detail}) from exc

            normalized_total += len(normalized_image["image_bytes"])
            if normalized_total > _MAX_CAROUSEL_NORMALIZED_BYTES:
                limit_mib = _MAX_CAROUSEL_NORMALIZED_BYTES / (1024 * 1024)
                raise serializers.ValidationError(
                    f"The combined processed carousel images exceed the configured limit of {limit_mib:g} MiB."
                )
            normalized_images.append(normalized_image)

        return normalized_images

    def to_internal_value(self, data):
        if "image" in data and "images" in data:
            raise serializers.ValidationError({
                "images": "Send either 'image' or repeated 'images' fields, not both."
            })
        return super().to_internal_value(data)

    def validate(self, attrs):
        history = attrs.get("messages", [])
        message = attrs.get("message", "")
        image = attrs.get("image")
        images = attrs.get("images")

        if history:
            if history[0]["role"] != "user" or history[-1]["role"] != "assistant":
                raise serializers.ValidationError(
                    {"messages": "Conversation history must start with a user message and end with an assistant response."}
                )
            expected_role = "user"
            for item in history:
                if item["role"] != expected_role:
                    raise serializers.ValidationError(
                        {"messages": "Conversation messages must alternate between user and assistant."}
                    )
                expected_role = "assistant" if expected_role == "user" else "user"
            if not message:
                raise serializers.ValidationError(
                    {"message": "Enter a message to continue the conversation."}
                )

        previous_result = attrs.get("previous_result")
        if previous_result is not None and not history:
            raise serializers.ValidationError(
                {"previous_result": "A previous result requires conversation history."}
            )
        if previous_result and "hashtag_count" not in self.initial_data:
            # Older clients may omit the count on follow-ups. Preserve the
            # existing count instead of accidentally resetting it to five.
            attrs["hashtag_count"] = previous_result["hashtag_count"]

        if image is None and not images:
            if not message.strip():
                raise serializers.ValidationError(
                    {"message": "Enter a prompt or upload an image to generate a caption."}
                )
            attrs["image_bytes"] = None
            attrs["image_mime_type"] = None
        elif images:
            attrs["image_bytes"] = None
            attrs["image_mime_type"] = None
            attrs["normalized_images"] = images
        else:
            attrs["image_bytes"] = self._normalized_image_bytes
            attrs["image_mime_type"] = self._image_mime_type
        return attrs
