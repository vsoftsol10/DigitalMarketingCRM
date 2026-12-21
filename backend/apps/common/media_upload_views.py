import logging
import time
import uuid
from datetime import timedelta
from io import BytesIO
from pathlib import PurePosixPath

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exceptions import BadRequestException, ResourceNotFoundException
from apps.common.media_storage.exceptions import (
    MediaStorageConfigurationError,
    MediaStorageError,
)
from apps.common.media_storage.r2 import R2MediaStorage
from apps.common.media_storage.validation import media_signature_matches
from apps.common.models import R2UploadSession
from apps.common.responses import success_response
from apps.organizations.selectors import get_organization_by_id

from .media_upload_serializers import (
    R2UploadSessionCompleteSerializer,
    R2UploadSessionCreateSerializer,
)

logger = logging.getLogger(__name__)
VIDEO_QUEUE_LEASE_SECONDS = 120


class R2StorageUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "R2 media storage is temporarily unavailable."
    default_code = "r2_storage_unavailable"


class MediaInspectionUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Media inspection is temporarily unavailable."
    default_code = "media_inspection_unavailable"


class VideoInspectionQueueUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Video inspection could not be queued. Retry verification."
    default_code = "video_inspection_queue_unavailable"


def _get_owned_organization(organization_id, user):
    organization = get_organization_by_id(organization_id)
    if not organization:
        raise ResourceNotFoundException("Organization not found.")
    if organization.created_by_id != user.id:
        raise PermissionDenied("You do not have access to this organization.")
    return organization


def _storage_error(exc, operation):
    # Never return the provider exception text; SDK errors can contain URLs or
    # request details that should not be exposed to API clients.
    logger.warning(
        "R2 upload session operation failed operation=%s error_type=%s",
        operation,
        type(exc).__name__,
    )
    raise R2StorageUnavailable() from exc


def _upload_session_data(session):
    data = {"upload_id": str(session.id), "status": session.status}
    if session.status == R2UploadSession.Status.COMPLETED:
        data.update({
            "object_key": session.object_key,
            "public_url": R2MediaStorage().public_url(session.object_key),
            "file_size": session.actual_size,
            "metadata": session.metadata or {},
        })
    elif session.status == R2UploadSession.Status.FAILED:
        data["error"] = {
            "code": session.processing_error_code or "VIDEO_INSPECTION_FAILED",
            "message": session.processing_error_message
            or "Video inspection failed. Retry verification or upload the file again.",
            "retryable": session.processing_retryable,
        }
    return data


def _session_state_response(session):
    code = (
        status.HTTP_202_ACCEPTED
        if session.status == R2UploadSession.Status.PROCESSING
        else status.HTTP_200_OK
    )
    message = {
        R2UploadSession.Status.PROCESSING: "Video inspection is processing.",
        R2UploadSession.Status.COMPLETED: "R2 upload verified.",
        R2UploadSession.Status.FAILED: "Video inspection failed.",
    }.get(session.status, "R2 upload session status retrieved.")
    return success_response(
        data=_upload_session_data(session),
        message=message,
        status_code=code,
    )


def _dispatch_video_inspection(session_id, processing_token):
    from apps.common.tasks import enqueue_video_metadata_inspection

    try:
        enqueue_video_metadata_inspection(session_id, processing_token)
    except Exception as exc:
        R2UploadSession.objects.filter(
            id=session_id,
            status=R2UploadSession.Status.PROCESSING,
            processing_token=processing_token,
        ).update(
            status=R2UploadSession.Status.PENDING,
            processing_token=None,
            processing_worker_token=None,
            processing_started_at=None,
            processing_lease_expires_at=None,
        )
        logger.warning(
            "r2_video_inspection event=queue_failed upload_id=%s error_type=%s",
            session_id,
            type(exc).__name__,
        )
        raise VideoInspectionQueueUnavailable() from None


class R2UploadSessionCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, organization_id):
        organization = _get_owned_organization(organization_id, request.user)
        serializer = R2UploadSessionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        extension = PurePosixPath(data["filename"]).suffix.lower()
        object_key = (
            f"organizations/{organization.pk}/media/{uuid.uuid4().hex}{extension}"
        )
        expires_in = settings.R2_UPLOAD_URL_TTL_SECONDS
        expires_at = timezone.now() + timedelta(
            seconds=settings.R2_UPLOAD_SESSION_TTL_SECONDS
        )
        try:
            storage = R2MediaStorage()
            upload_url = storage.create_upload_url(
                object_key,
                content_type=data["content_type"],
                expires_in=expires_in,
            )
            public_url = storage.public_url(object_key)
        except (MediaStorageConfigurationError, MediaStorageError) as exc:
            _storage_error(exc, "create_upload_session")

        session = R2UploadSession.objects.create(
            user=request.user,
            organization=organization,
            object_key=object_key,
            original_filename=data["filename"],
            content_type=data["content_type"],
            media_type="IMAGE" if data["content_type"].startswith("image/") else "VIDEO",
            expected_size=data["file_size"],
            expires_at=expires_at,
        )
        return success_response(
            data={
                "upload_id": str(session.id),
                "object_key": session.object_key,
                "upload_url": upload_url,
                "public_url": public_url,
                "expires_in": expires_in,
                "expires_at": session.expires_at,
                "method": "PUT",
                "headers": {"Content-Type": session.content_type},
                "status": session.status,
            },
            message="R2 upload session created.",
            status_code=status.HTTP_201_CREATED,
        )


class R2UploadSessionCompleteAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, organization_id):
        organization = _get_owned_organization(organization_id, request.user)
        serializer = R2UploadSessionCompleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        session = R2UploadSession.objects.filter(
            id=serializer.validated_data["upload_id"],
            organization=organization,
            user=request.user,
            is_deleted=False,
        ).first()
        if not session:
            raise ResourceNotFoundException("R2 upload session not found.")
        if session.status in {
            R2UploadSession.Status.COMPLETED,
            R2UploadSession.Status.PROCESSING,
        }:
            return _session_state_response(session)
        if session.status == R2UploadSession.Status.FAILED and not session.processing_retryable:
            return _session_state_response(session)
        if session.status == R2UploadSession.Status.EXPIRED or session.expires_at <= timezone.now():
            if session.status != R2UploadSession.Status.EXPIRED:
                R2UploadSession.objects.filter(
                    id=session.id,
                    status=R2UploadSession.Status.PENDING,
                ).update(status=R2UploadSession.Status.EXPIRED, updated_at=timezone.now())
                session.status = R2UploadSession.Status.EXPIRED
            raise BadRequestException("The R2 upload session has expired.")

        storage = R2MediaStorage()
        try:
            verification_started = time.perf_counter()
            metadata = storage.get_metadata(session.object_key)
            if metadata.size != session.expected_size:
                raise BadRequestException(
                    "The uploaded object size does not match the upload session."
                )
            if (metadata.content_type or "").lower() != session.content_type.lower():
                raise BadRequestException(
                    "The uploaded object content type does not match the upload session."
                )
            prefix = storage.read_prefix(session.object_key)
            if not media_signature_matches(session.content_type, prefix):
                raise BadRequestException(
                    "The uploaded file content does not match the declared media type."
                )
            logger.info(
                "r2_video_inspection_stage stage=r2_object_verification upload_id=%s "
                "duration_ms=%d bytes=%d",
                session.id,
                int((time.perf_counter() - verification_started) * 1000),
                metadata.size,
            )
        except MediaStorageError as exc:
            if "object was not found" in str(exc).lower():
                raise BadRequestException("The uploaded object was not found in R2.") from exc
            _storage_error(exc, "verify_upload_session")
        except MediaStorageConfigurationError as exc:
            _storage_error(exc, "verify_upload_session")

        media_metadata = {"content_type": session.content_type}
        if session.media_type == "IMAGE":
            with transaction.atomic():
                locked_session = R2UploadSession.objects.select_for_update().get(pk=session.pk)
                if locked_session.status == R2UploadSession.Status.COMPLETED:
                    return _session_state_response(locked_session)
                if locked_session.status in {
                    R2UploadSession.Status.PROCESSING,
                    R2UploadSession.Status.FAILED,
                    R2UploadSession.Status.EXPIRED,
                }:
                    return _session_state_response(locked_session)
                image_started = time.perf_counter()
                try:
                    with storage.open_file(locked_session.object_key) as reader:
                        image_bytes = reader.stream.read(locked_session.expected_size + 1)
                    with Image.open(BytesIO(image_bytes)) as image:
                        image.verify()
                    with Image.open(BytesIO(image_bytes)) as image:
                        media_metadata.update({
                            "width": image.width,
                            "height": image.height,
                            "format": image.format,
                        })
                except (MediaStorageConfigurationError, MediaStorageError) as exc:
                    _storage_error(exc, "read_uploaded_image")
                except Exception as exc:
                    raise BadRequestException(
                        "The uploaded image could not be decoded."
                    ) from exc
                _mark_session_completed(locked_session, metadata.size, media_metadata)
                logger.info(
                    "r2_upload_stage stage=image_verification upload_id=%s duration_ms=%d",
                    locked_session.id,
                    int((time.perf_counter() - image_started) * 1000),
                )
                return _session_state_response(locked_session)

        with transaction.atomic():
            locked_session = (
                R2UploadSession.objects.select_for_update()
                .filter(pk=session.pk, is_deleted=False)
                .first()
            )
            if not locked_session:
                raise ResourceNotFoundException("R2 upload session not found.")
            if locked_session.status in {
                R2UploadSession.Status.COMPLETED,
                R2UploadSession.Status.PROCESSING,
            }:
                return _session_state_response(locked_session)
            if (
                locked_session.status == R2UploadSession.Status.FAILED
                and not locked_session.processing_retryable
            ):
                return _session_state_response(locked_session)
            if locked_session.status == R2UploadSession.Status.EXPIRED:
                raise BadRequestException("The R2 upload session has expired.")

            processing_token = uuid.uuid4()
            locked_session.status = R2UploadSession.Status.PROCESSING
            locked_session.processing_token = processing_token
            locked_session.processing_worker_token = None
            locked_session.processing_started_at = None
            locked_session.processing_lease_expires_at = timezone.now() + timedelta(
                seconds=VIDEO_QUEUE_LEASE_SECONDS
            )
            locked_session.processing_error_code = ""
            locked_session.processing_error_message = ""
            locked_session.processing_retryable = False
            db_started = time.perf_counter()
            locked_session.save(update_fields=[
                "status",
                "processing_token",
                "processing_worker_token",
                "processing_started_at",
                "processing_lease_expires_at",
                "processing_error_code",
                "processing_error_message",
                "processing_retryable",
                "updated_at",
            ])
            logger.info(
                "r2_video_inspection_stage stage=database_status_update upload_id=%s "
                "status=PROCESSING duration_ms=%d",
                locked_session.id,
                int((time.perf_counter() - db_started) * 1000),
            )
            transaction.on_commit(
                lambda: _dispatch_video_inspection(
                    locked_session.id,
                    processing_token,
                )
            )
            locked_session.refresh_from_db()
            return _session_state_response(locked_session)


class R2UploadSessionStatusAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, organization_id, upload_id):
        organization = _get_owned_organization(organization_id, request.user)
        session = R2UploadSession.objects.filter(
            id=upload_id,
            user=request.user,
            organization=organization,
            is_deleted=False,
        ).first()
        if not session:
            raise ResourceNotFoundException("R2 upload session not found.")
        return _session_state_response(session)


def _mark_session_completed(session, actual_size, media_metadata):
    session.status = R2UploadSession.Status.COMPLETED
    session.actual_size = actual_size
    session.metadata = media_metadata
    session.completed_at = timezone.now()
    session.save(update_fields=[
        "status",
        "actual_size",
        "metadata",
        "completed_at",
        "updated_at",
    ])
