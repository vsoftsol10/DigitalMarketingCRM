import logging
import uuid
from datetime import timedelta
from pathlib import PurePosixPath

from django.conf import settings
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from apps.common.media_storage.exceptions import MediaStorageConfigurationError, MediaStorageError
from apps.common.media_storage.r2 import R2MediaStorage
from apps.common.responses import success_response
from apps.common.throttles import RedisRateThrottle

from .models import ProfileImageUploadSession
from .profile_image_completion import claim_profile_upload, finish_profile_upload, release_profile_upload
from .profile_image_processing import read_verified_profile_image
from .profile_image_storage import profile_staging_storage
from .serializers import ProfileImageUploadCompleteSerializer, ProfileImageUploadCreateSerializer

logger = logging.getLogger(__name__)


class ProfileImageCreateThrottle(RedisRateThrottle):
    scope = "profile_image_upload_create"


class ProfileImageCompleteThrottle(RedisRateThrottle):
    scope = "profile_image_upload_complete"


class ProfileImageStorageUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Profile image storage is temporarily unavailable."
    default_code = "profile_image_storage_unavailable"


def _storage_unavailable(user, operation, exc):
    logger.warning(
        "profile_image_r2 operation_failed operation=%s user_id=%s error_type=%s",
        operation, user.pk, type(exc).__name__,
    )
    raise ProfileImageStorageUnavailable() from None


def _completion_data(session):
    return {
        "upload_id": str(session.id),
        "status": session.status,
        "actual_size": session.actual_size,
    }


class ProfileImageUploadSessionCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ProfileImageCreateThrottle]

    def post(self, request):
        serializer = ProfileImageUploadCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        extension = PurePosixPath(data["filename"]).suffix.lower()
        object_key = f"users/{request.user.pk}/profile/uploads/{uuid.uuid4().hex}{extension}"
        expires_in = settings.R2_UPLOAD_URL_TTL_SECONDS
        expires_at = timezone.now() + timedelta(
            seconds=settings.R2_UPLOAD_SESSION_TTL_SECONDS
        )
        try:
            upload_url = profile_staging_storage().create_sized_upload_url(
                object_key, content_type=data["content_type"],
                content_length=data["file_size"], expires_in=expires_in,
            )
        except (MediaStorageConfigurationError, MediaStorageError) as exc:
            _storage_unavailable(request.user, "create_upload_session", exc)

        session = ProfileImageUploadSession.objects.create(
            user=request.user, object_key=object_key, staging_is_private=True,
            original_filename=data["filename"], content_type=data["content_type"],
            expected_size=data["file_size"], expires_at=expires_at,
        )
        return success_response(
            data={
                "upload_id": str(session.id), "upload_url": upload_url, "method": "PUT",
                "headers": {"Content-Type": session.content_type},
                "expires_in": expires_in, "expires_at": session.expires_at,
                "status": session.status,
            },
            message="Profile image upload session created.",
            status_code=status.HTTP_201_CREATED,
        )


class ProfileImageUploadSessionCompleteAPIView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ProfileImageCompleteThrottle]

    def post(self, request, upload_id):
        serializer = ProfileImageUploadCompleteSerializer(data={"upload_id": upload_id})
        serializer.is_valid(raise_exception=True)
        session, token = claim_profile_upload(serializer.validated_data["upload_id"], request.user)
        if token is not None:
            # The lease is committed before any R2 calls or decoding. A unique
            # final key per lease fences out workers that finish after expiry.
            extension = PurePosixPath(session.original_filename).suffix.lower()
            final_key = f"users/{request.user.pk}/profile/final/{token.hex}{extension}"
            try:
                staging = profile_staging_storage()
                with read_verified_profile_image(staging, session) as sanitized:
                    R2MediaStorage().upload_file(final_key, sanitized, content_type=session.content_type)
            except (MediaStorageConfigurationError, MediaStorageError) as exc:
                release_profile_upload(session, token)
                _storage_unavailable(request.user, "verify_upload_session", exc)
            except ValidationError:
                release_profile_upload(session, token, failed=True)
                raise
            # If this commit fails, the lease expires and a new attempt uses a
            # different key. The unreferenced object is never attached.
            session = finish_profile_upload(session, token, final_key)
        return success_response(
            data=_completion_data(session), message="Profile image upload verified."
        )
