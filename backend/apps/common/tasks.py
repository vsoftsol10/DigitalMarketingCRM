"""Background processing and recovery for R2 media uploads."""

import logging
import time
import uuid
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from apps.common.media_storage.exceptions import (
    MediaStorageConfigurationError,
    MediaStorageError,
)
from apps.common.media_storage.r2 import R2Configuration, R2MediaStorage
from apps.common.media_storage.validation import media_signature_matches
from apps.common.media_storage.video_metadata import (
    VideoMetadataError,
    VideoMetadataProcessingCancelled,
    VideoMetadataToolUnavailable,
    extract_video_metadata,
)
from apps.common.models import R2UploadSession

logger = logging.getLogger(__name__)

QUEUE_LEASE = timedelta(minutes=2)
WORKER_LEASE = timedelta(minutes=5)
MAX_VIDEO_INSPECTION_RETRIES = 3
MAX_VIDEO_INSPECTION_ATTEMPTS = 8
RECOVERY_BATCH_SIZE = 100


def enqueue_video_metadata_inspection(session_id, processing_token):
    return inspect_r2_video_metadata_task.apply_async(
        args=[str(session_id), str(processing_token)],
    )


@shared_task(name="apps.common.tasks.r2_worker_storage_diagnostic_task")
def r2_worker_storage_diagnostic_task(upload_id):
    """Safely verify worker R2 configuration and metadata access for one session."""
    from django.conf import settings

    required_settings = (
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "R2_ENDPOINT_URL",
        "R2_REGION",
        "R2_PUBLIC_URL",
    )
    setting_presence = {
        name: bool(str(getattr(settings, name, "") or "").strip())
        for name in required_settings
    }
    result = {
        "settings_module": getattr(settings, "SETTINGS_MODULE", "unknown"),
        "settings_present": setting_presence,
        "bucket_name": str(getattr(settings, "R2_BUCKET_NAME", "") or "").strip(),
        "configuration_valid": False,
        "boto3_available": False,
        "metadata_retrieval_ok": False,
        "error_type": None,
    }

    try:
        configuration = R2Configuration.from_django_settings()
        result["configuration_valid"] = True
        result["bucket_name"] = configuration.bucket_name
        storage = R2MediaStorage(configuration=configuration)
        # Accessing the property confirms boto3 is importable and the client can
        # be initialized in this worker process without exposing client config.
        storage.client
        result["boto3_available"] = True
        session = R2UploadSession.objects.get(id=upload_id, is_deleted=False)
        storage.get_metadata(session.object_key)
        result["metadata_retrieval_ok"] = True
    except R2UploadSession.DoesNotExist:
        result["error_type"] = "UploadSessionNotFound"
    except Exception as exc:
        result["error_type"] = type(exc).__name__

    logger.info(
        "r2_worker_storage_diagnostic settings_module=%s settings_present=%s "
        "bucket_name=%s configuration_valid=%s boto3_available=%s "
        "metadata_retrieval_ok=%s error_type=%s",
        result["settings_module"],
        setting_presence,
        result["bucket_name"],
        result["configuration_valid"],
        result["boto3_available"],
        result["metadata_retrieval_ok"],
        result["error_type"] or "none",
    )
    return result


def _claim_worker(session_id, processing_token, worker_token):
    now = timezone.now()
    with transaction.atomic():
        session = (
            R2UploadSession.objects.select_for_update()
            .filter(
                id=session_id,
                status=R2UploadSession.Status.PROCESSING,
                is_deleted=False,
            )
            .first()
        )
        if not session or str(session.processing_token) != processing_token:
            return None
        if (
            session.processing_worker_token
            and session.processing_lease_expires_at
            and session.processing_lease_expires_at > now
        ):
            return None

        session.processing_worker_token = worker_token
        session.processing_started_at = now
        session.processing_lease_expires_at = now + WORKER_LEASE
        session.processing_attempts += 1
        session.save(update_fields=[
            "processing_worker_token",
            "processing_started_at",
            "processing_lease_expires_at",
            "processing_attempts",
            "updated_at",
        ])
        return session


def _heartbeat(session_id, processing_token, worker_token):
    updated = R2UploadSession.objects.filter(
        id=session_id,
        status=R2UploadSession.Status.PROCESSING,
        processing_token=processing_token,
        processing_worker_token=worker_token,
    ).update(processing_lease_expires_at=timezone.now() + WORKER_LEASE)
    if not updated:
        raise VideoMetadataProcessingCancelled()


def _complete_session(session_id, processing_token, worker_token, metadata, actual_size):
    started = time.perf_counter()
    with transaction.atomic():
        session = (
            R2UploadSession.objects.select_for_update()
            .filter(
                id=session_id,
                status=R2UploadSession.Status.PROCESSING,
                processing_token=processing_token,
                processing_worker_token=worker_token,
            )
            .first()
        )
        if not session:
            return False
        session.status = R2UploadSession.Status.COMPLETED
        session.actual_size = actual_size
        session.metadata = {"content_type": session.content_type, **metadata}
        session.completed_at = timezone.now()
        _clear_processing_fields(session)
        session.save(update_fields=[
            "status",
            "actual_size",
            "metadata",
            "completed_at",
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
        "status=COMPLETED duration_ms=%d",
        session_id,
        int((time.perf_counter() - started) * 1000),
    )
    return True


def _clear_processing_fields(session):
    session.processing_token = None
    session.processing_worker_token = None
    session.processing_started_at = None
    session.processing_lease_expires_at = None
    session.processing_error_code = ""
    session.processing_error_message = ""
    session.processing_retryable = False


def _mark_failed(
    session_id,
    processing_token,
    worker_token,
    *,
    code,
    message,
    retryable,
):
    started = time.perf_counter()
    with transaction.atomic():
        session = (
            R2UploadSession.objects.select_for_update()
            .filter(
                id=session_id,
                status=R2UploadSession.Status.PROCESSING,
                processing_token=processing_token,
                processing_worker_token=worker_token,
            )
            .first()
        )
        if not session:
            return False
        session.status = R2UploadSession.Status.FAILED
        session.processing_error_code = code
        session.processing_error_message = message
        session.processing_retryable = retryable
        _clear_processing_fields(session)
        # Keep the safe terminal error fields set by the caller.
        session.processing_error_code = code
        session.processing_error_message = message
        session.processing_retryable = retryable
        session.save(update_fields=[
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
        "status=FAILED error_code=%s duration_ms=%d",
        session_id,
        code,
        int((time.perf_counter() - started) * 1000),
    )
    return True


def _prepare_retry(session_id, processing_token, worker_token, countdown):
    with transaction.atomic():
        session = (
            R2UploadSession.objects.select_for_update()
            .filter(
                id=session_id,
                status=R2UploadSession.Status.PROCESSING,
                processing_token=processing_token,
                processing_worker_token=worker_token,
            )
            .first()
        )
        if not session:
            return False
        session.processing_worker_token = None
        session.processing_started_at = None
        session.processing_lease_expires_at = (
            timezone.now() + timedelta(seconds=countdown) + QUEUE_LEASE
        )
        session.save(update_fields=[
            "processing_worker_token",
            "processing_started_at",
            "processing_lease_expires_at",
            "updated_at",
        ])
    return True


def _is_missing_object(error):
    message = str(error).lower()
    return "nosuchkey" in message or "not found" in message


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=MAX_VIDEO_INSPECTION_RETRIES,
    soft_time_limit=25 * 60,
    time_limit=30 * 60,
)
def inspect_r2_video_metadata_task(self, session_id, processing_token):
    """Validate and inspect one R2 video using a leased, idempotent claim."""
    worker_token = str(uuid.uuid4())
    session = _claim_worker(session_id, processing_token, worker_token)
    if not session:
        logger.info(
            "r2_video_inspection event=duplicate_or_stale_task_skipped upload_id=%s",
            session_id,
        )
        return {"skipped": True}

    try:
        storage = R2MediaStorage()
        verification_started = time.perf_counter()
        object_metadata = storage.get_metadata(session.object_key)
        if (
            object_metadata.size != session.expected_size
            or (object_metadata.content_type or "").lower() != session.content_type.lower()
        ):
            raise VideoMetadataError("Uploaded video metadata did not match the session.")
        from .media_storage.r2 import PinnedR2VideoStorage
        etag = object_metadata.etag
        has_verified_etag = (
            isinstance(etag, str) and bool(etag.strip()) and not etag.startswith("W/")
        )
        pinned_storage = (
            PinnedR2VideoStorage(storage, etag, object_metadata.size)
            if has_verified_etag else storage
        )
        prefix = pinned_storage.read_prefix(session.object_key)
        if not media_signature_matches(session.content_type, prefix):
            raise VideoMetadataError("Uploaded video signature was invalid.")
        logger.info(
            "r2_video_inspection_stage stage=r2_object_verification upload_id=%s "
            "duration_ms=%d bytes=%d",
            session_id,
            int((time.perf_counter() - verification_started) * 1000),
            object_metadata.size,
        )

        metadata = extract_video_metadata(
            pinned_storage,
            session.object_key,
            expected_size=session.expected_size,
            max_size=session.expected_size,
            content_type=session.content_type,
            correlation_id=str(session_id),
            heartbeat=lambda: _heartbeat(session_id, processing_token, worker_token),
            expected_etag=etag if has_verified_etag else None,
        )
        _complete_session(
            session_id,
            processing_token,
            worker_token,
            {**metadata, "verified_r2_etag": etag if has_verified_etag else None},
            object_metadata.size,
        )
        return {"status": R2UploadSession.Status.COMPLETED}
    except VideoMetadataError:
        _mark_failed(
            session_id,
            processing_token,
            worker_token,
            code="VIDEO_VALIDATION_FAILED",
            message="The uploaded video could not be validated. Select a valid video and upload it again.",
            retryable=False,
        )
        return {"status": R2UploadSession.Status.FAILED}
    except VideoMetadataToolUnavailable:
        _mark_failed(
            session_id,
            processing_token,
            worker_token,
            code="VIDEO_INSPECTION_UNAVAILABLE",
            message="Video inspection is temporarily unavailable. Retry verification.",
            retryable=True,
        )
        return {"status": R2UploadSession.Status.FAILED}
    except VideoMetadataProcessingCancelled:
        logger.info(
            "r2_video_inspection event=claim_lost upload_id=%s",
            session_id,
        )
        return {"skipped": True}
    except MediaStorageConfigurationError as exc:
        return _retry_or_fail(
            self,
            session_id,
            processing_token,
            worker_token,
            exc,
            code="R2_CONFIGURATION_UNAVAILABLE",
        )
    except MediaStorageError as exc:
        if _is_missing_object(exc):
            _mark_failed(
                session_id,
                processing_token,
                worker_token,
                code="R2_OBJECT_MISSING",
                message="The uploaded video is no longer available in storage. Upload it again.",
                retryable=False,
            )
            return {"status": R2UploadSession.Status.FAILED}
        return _retry_or_fail(
            self,
            session_id,
            processing_token,
            worker_token,
            exc,
        )
    except Exception as exc:
        logger.warning(
            "r2_video_inspection event=unexpected_failure upload_id=%s error_type=%s",
            session_id,
            type(exc).__name__,
        )
        return _retry_or_fail(
            self,
            session_id,
            processing_token,
            worker_token,
            exc,
            code="VIDEO_INSPECTION_FAILED",
        )


def _retry_or_fail(
    task,
    session_id,
    processing_token,
    worker_token,
    error,
    *,
    code="R2_TEMPORARY_FAILURE",
):
    retries = task.request.retries
    if retries < MAX_VIDEO_INSPECTION_RETRIES:
        countdown = min(60, 10 * (2 ** retries))
        if _prepare_retry(session_id, processing_token, worker_token, countdown):
            logger.warning(
                "r2_video_inspection event=retry_scheduled upload_id=%s "
                "attempt=%d error_type=%s",
                session_id,
                retries + 1,
                type(error).__name__,
            )
            raise task.retry(exc=error, countdown=countdown)
        return {"skipped": True}

    _mark_failed(
        session_id,
        processing_token,
        worker_token,
        code=code,
        message="Video inspection failed temporarily. Retry verification.",
        retryable=True,
    )
    return {"status": R2UploadSession.Status.FAILED}


@shared_task
def recover_stale_r2_video_inspections_task():
    """Requeue jobs whose worker or initial broker dispatch was lost."""
    now = timezone.now()
    stale_ids = list(
        R2UploadSession.objects.filter(
            status=R2UploadSession.Status.PROCESSING,
            processing_lease_expires_at__lte=now,
            is_deleted=False,
        ).order_by("processing_lease_expires_at").values_list("id", flat=True)[
            :RECOVERY_BATCH_SIZE
        ]
    )
    requeued = 0
    for session_id in stale_ids:
        with transaction.atomic():
            session = (
                R2UploadSession.objects.select_for_update()
                .filter(
                    id=session_id,
                    status=R2UploadSession.Status.PROCESSING,
                    processing_lease_expires_at__lte=timezone.now(),
                    is_deleted=False,
                )
                .first()
            )
            if not session:
                continue
            if session.processing_attempts >= MAX_VIDEO_INSPECTION_ATTEMPTS:
                session.status = R2UploadSession.Status.FAILED
                session.processing_error_code = "VIDEO_WORKER_RECOVERY_LIMIT"
                session.processing_error_message = (
                    "Video inspection could not be completed after multiple attempts. "
                    "Retry verification or upload the file again."
                )
                session.processing_retryable = True
                _clear_processing_fields(session)
                session.processing_error_code = "VIDEO_WORKER_RECOVERY_LIMIT"
                session.processing_error_message = (
                    "Video inspection could not be completed after multiple attempts. "
                    "Retry verification or upload the file again."
                )
                session.processing_retryable = True
                session.save(update_fields=[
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
                continue
            processing_token = uuid.uuid4()
            session.processing_token = processing_token
            session.processing_worker_token = None
            session.processing_started_at = None
            session.processing_lease_expires_at = timezone.now() + QUEUE_LEASE
            session.save(update_fields=[
                "processing_token",
                "processing_worker_token",
                "processing_started_at",
                "processing_lease_expires_at",
                "updated_at",
            ])

        try:
            enqueue_video_metadata_inspection(session_id, processing_token)
            requeued += 1
        except Exception as exc:
            logger.warning(
                "r2_video_inspection event=recovery_enqueue_failed upload_id=%s "
                "error_type=%s",
                session_id,
                type(exc).__name__,
            )
    return {"requeued": requeued}
