from pathlib import PurePosixPath

from django.contrib.auth.password_validation import validate_password
from django.db.models import Q
from django.utils import timezone

from rest_framework import serializers
from rest_framework.exceptions import APIException

from apps.accounts.models import ProfileImageUploadSession, User
from apps.common.media_storage.r2 import R2MediaStorage


PROFILE_IMAGE_MAX_BYTES = 5 * 1024 * 1024
PROFILE_IMAGE_TYPES = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
}


class ProfileImageUploadInvalid(APIException):
    status_code = 400
    default_detail = {
        "detail": "This profile image upload is unavailable or expired. Upload it again.",
        "code": "profile_image_upload_invalid",
    }

# ============================================================
# USER SERIALIZER
# ============================================================


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.ReadOnlyField()
    profile_image = serializers.SerializerMethodField()

    class Meta:
        model = User

        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "phone",
            "profile_image",
        )

    def get_profile_image(self, user):
        if user.profile_image_r2_key:
            return R2MediaStorage().public_url(user.profile_image_r2_key)
        if not user.profile_image:
            return None
        try:
            return user.profile_image.url
        except (ValueError, AttributeError):
            return None


# ============================================================
# PROFILE UPDATE SERIALIZER
# ============================================================


class UserProfileUpdateSerializer(serializers.ModelSerializer):
    profile_image_upload_id = serializers.UUIDField(required=False, write_only=True)

    class Meta:
        model = User

        fields = (
            "first_name",
            "last_name",
            "phone",
            "profile_image_upload_id",
        )

    def to_internal_value(self, data):
        if hasattr(data, "get") and data.get("profile_image"):
            raise serializers.ValidationError({
                "profile_image": (
                    "Upload profile images through the R2 profile image upload API."
                )
            })
        return super().to_internal_value(data)

    def validate_first_name(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError("First name is required.")

        return value

    def validate_last_name(self, value):
        return value.strip()

    def validate_phone(self, value):
        return value.strip()

    def update(self, instance, validated_data):
        upload_id = validated_data.pop("profile_image_upload_id", None)
        if upload_id:
            session = (
                ProfileImageUploadSession.objects.select_for_update()
                .filter(
                    id=upload_id,
                    user=instance,
                    status=ProfileImageUploadSession.Status.COMPLETED,
                )
                .exclude(final_object_key="")
                .filter(
                    Q(expires_at__gt=timezone.now())
                    | Q(attached_at__isnull=False, final_object_key=instance.profile_image_r2_key)
                )
                .first()
            )
            if not session:
                raise ProfileImageUploadInvalid()
            if session.attached_at and instance.profile_image_r2_key != session.final_object_key:
                raise ProfileImageUploadInvalid()
            instance.profile_image_r2_key = session.final_object_key
            if not session.attached_at:
                session.attached_at = timezone.now()
                session.save(update_fields=["attached_at", "updated_at"])

        return super().update(instance, validated_data)

    def validate_profile_image_upload_id(self, value):
        if not ProfileImageUploadSession.objects.filter(
            id=value,
            user=self.instance,
            status=ProfileImageUploadSession.Status.COMPLETED,
        ).exclude(final_object_key="").filter(
            Q(expires_at__gt=timezone.now())
            | Q(
                attached_at__isnull=False,
                final_object_key=self.instance.profile_image_r2_key,
            )
        ).exists():
            raise ProfileImageUploadInvalid()
        return value


class ProfileImageUploadCreateSerializer(serializers.Serializer):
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
        extension = PurePosixPath(value).suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise serializers.ValidationError("Only JPEG, PNG, and WebP images are allowed.")
        return value

    def validate(self, attrs):
        content_type = attrs["content_type"].lower()
        extension = PurePosixPath(attrs["filename"]).suffix.lower()
        if extension not in PROFILE_IMAGE_TYPES.get(content_type, set()):
            raise serializers.ValidationError({
                "filename": "The filename extension does not match the image content type."
            })
        if content_type not in PROFILE_IMAGE_TYPES:
            raise serializers.ValidationError({
                "content_type": "Only JPEG, PNG, and WebP images are allowed."
            })
        if attrs["file_size"] > PROFILE_IMAGE_MAX_BYTES:
            raise serializers.ValidationError({
                "file_size": "Profile image must be 5 MB or smaller."
            })
        attrs["content_type"] = content_type
        return attrs


class ProfileImageUploadCompleteSerializer(serializers.Serializer):
    upload_id = serializers.UUIDField()


# ============================================================
# CHANGE PASSWORD
# ============================================================


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )

    new_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )

    confirm_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )

    def validate(self, attrs):
        user = self.context["request"].user

        # ------------------------------------------
        # CURRENT PASSWORD
        # ------------------------------------------

        if not user.check_password(attrs["current_password"]):
            raise serializers.ValidationError(
                {"current_password": ("Current password is incorrect.")}
            )

        # ------------------------------------------
        # CONFIRM PASSWORD
        # ------------------------------------------

        if attrs["new_password"] != attrs["confirm_password"]:
            raise serializers.ValidationError(
                {"confirm_password": ("Passwords do not match.")}
            )

        # ------------------------------------------
        # PREVENT SAME PASSWORD
        # ------------------------------------------

        if attrs["current_password"] == attrs["new_password"]:
            raise serializers.ValidationError(
                {
                    "new_password": (
                        "New password must be different " "from the current password."
                    )
                }
            )

        # ------------------------------------------
        # DJANGO PASSWORD VALIDATORS
        # ------------------------------------------

        validate_password(
            attrs["new_password"],
            user,
        )

        return attrs


# ============================================================
# LOGIN
# ============================================================


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()

    password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )
