from pathlib import PurePosixPath

from django.conf import settings
from rest_framework import serializers


MIME_EXTENSIONS = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
    "video/mp4": {".mp4"},
    "video/quicktime": {".mov"},
}


class R2UploadSessionCreateSerializer(serializers.Serializer):
    filename = serializers.CharField(max_length=255, trim_whitespace=True)
    content_type = serializers.CharField(max_length=100, trim_whitespace=True)
    file_size = serializers.IntegerField(min_value=1)

    def validate_filename(self, value):
        if (
            value in {".", ".."}
            or "/" in value
            or "\\" in value
            or "\x00" in value
            or PurePosixPath(value).name != value
        ):
            raise serializers.ValidationError("Provide a filename without path components.")
        if value.startswith(".") or not PurePosixPath(value).suffix:
            raise serializers.ValidationError("The filename must have a supported extension.")
        return value

    def validate(self, attrs):
        content_type = attrs["content_type"].lower()
        filename = attrs["filename"]
        file_size = attrs["file_size"]
        extension = PurePosixPath(filename).suffix.lower()
        image_types = set(settings.MEDIA_UPLOAD_ALLOWED_IMAGE_TYPES)
        video_types = set(settings.MEDIA_UPLOAD_ALLOWED_VIDEO_TYPES)

        if content_type in image_types:
            max_size = settings.MEDIA_UPLOAD_MAX_IMAGE_BYTES
        elif content_type in video_types:
            max_size = settings.MEDIA_UPLOAD_MAX_VIDEO_BYTES
        else:
            raise serializers.ValidationError(
                {"content_type": "This media format is not supported."}
            )

        if extension not in MIME_EXTENSIONS.get(content_type, set()):
            raise serializers.ValidationError(
                {"filename": "The filename extension does not match the content type."}
            )
        if file_size > max_size:
            raise serializers.ValidationError(
                {"file_size": "This file exceeds the configured media upload limit."}
            )

        attrs["content_type"] = content_type
        return attrs


class R2UploadSessionCompleteSerializer(serializers.Serializer):
    upload_id = serializers.UUIDField()
