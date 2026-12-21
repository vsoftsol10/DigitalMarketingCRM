import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from .models import ProfileImageUploadSession


class ProfileImageProcessingConflict(APIException):
    status_code = 409
    default_detail = "This profile image is being verified. Please retry shortly."
    default_code = "profile_image_processing"


def claim_profile_upload(upload_id, user):
    """Claim a session briefly. Each lease gets its own immutable final key."""
    expired = False
    with transaction.atomic():
        session = (
            ProfileImageUploadSession.objects.select_for_update()
            .filter(id=upload_id, user=user).first()
        )
        if not session:
            raise NotFound("Profile image upload session not found.")
        if session.status == ProfileImageUploadSession.Status.COMPLETED:
            if not session.final_object_key:
                raise ValidationError("This legacy upload must be uploaded again.")
            return session, None
        if not session.staging_is_private:
            raise ValidationError("This upload must be started again.")
        if session.status not in {
            ProfileImageUploadSession.Status.PENDING,
            ProfileImageUploadSession.Status.PROCESSING,
        }:
            raise ValidationError("This profile image upload session cannot be completed.")
        now = timezone.now()
        if session.expires_at <= now:
            session.status = ProfileImageUploadSession.Status.EXPIRED
            session.processing_token = None
            session.processing_lease_expires_at = None
            session.save(update_fields=[
                "status", "processing_token", "processing_lease_expires_at", "updated_at",
            ])
            expired = True
        elif (
            session.status == ProfileImageUploadSession.Status.PROCESSING
            and session.processing_lease_expires_at
            and session.processing_lease_expires_at > now
        ):
            raise ProfileImageProcessingConflict()
        else:
            session.status = ProfileImageUploadSession.Status.PROCESSING
            session.processing_token = uuid.uuid4()
            session.processing_lease_expires_at = now + timedelta(
                seconds=settings.PROFILE_IMAGE_PROCESSING_LEASE_SECONDS
            )
            session.save(update_fields=[
                "status", "processing_token", "processing_lease_expires_at", "updated_at",
            ])
    if expired:
        raise ValidationError("This profile image upload session has expired.")
    return session, session.processing_token


def release_profile_upload(session, token, *, failed=False):
    # A worker whose lease was replaced cannot change the newer attempt.
    ProfileImageUploadSession.objects.filter(
        id=session.id, user_id=session.user_id,
        status=ProfileImageUploadSession.Status.PROCESSING, processing_token=token,
    ).update(
        status=(ProfileImageUploadSession.Status.FAILED if failed
                else ProfileImageUploadSession.Status.PENDING),
        processing_token=None, processing_lease_expires_at=None, updated_at=timezone.now(),
    )


def finish_profile_upload(session, token, final_key):
    with transaction.atomic():
        locked = (
            ProfileImageUploadSession.objects.select_for_update()
            .filter(id=session.id, user_id=session.user_id).first()
        )
        if not locked:
            raise NotFound("Profile image upload session not found.")
        if locked.status == ProfileImageUploadSession.Status.COMPLETED and locked.final_object_key:
            return locked
        now = timezone.now()
        if (
            locked.status != ProfileImageUploadSession.Status.PROCESSING
            or locked.processing_token != token
            or not locked.processing_lease_expires_at
            or locked.processing_lease_expires_at <= now
            or locked.expires_at <= now
        ):
            raise ProfileImageProcessingConflict()
        locked.final_object_key = final_key
        locked.actual_size = locked.expected_size
        locked.status = ProfileImageUploadSession.Status.COMPLETED
        locked.completed_at = now
        locked.processing_token = None
        locked.processing_lease_expires_at = None
        locked.save(update_fields=[
            "final_object_key", "actual_size", "status", "completed_at",
            "processing_token", "processing_lease_expires_at", "updated_at",
        ])
        return locked
