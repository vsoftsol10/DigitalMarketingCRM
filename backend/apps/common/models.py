import uuid

from django.db import models
from django.utils import timezone


class BaseModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    is_deleted = models.BooleanField(default=False)

    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True

    def soft_delete(self):
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=["is_deleted", "deleted_at", "updated_at"])


class R2UploadSession(BaseModel):
    """Ownership and verification state for a direct R2 upload."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"
        EXPIRED = "EXPIRED", "Expired"

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="r2_upload_sessions",
    )
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="r2_upload_sessions",
    )
    object_key = models.CharField(max_length=512, unique=True)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    media_type = models.CharField(
        max_length=10,
        choices=(("IMAGE", "Image"), ("VIDEO", "Video")),
    )
    expected_size = models.PositiveBigIntegerField()
    actual_size = models.PositiveBigIntegerField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    processing_token = models.UUIDField(null=True, blank=True)
    processing_worker_token = models.UUIDField(null=True, blank=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    processing_lease_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    processing_attempts = models.PositiveSmallIntegerField(default=0)
    processing_error_code = models.CharField(max_length=64, blank=True, default="")
    processing_error_message = models.CharField(max_length=255, blank=True, default="")
    processing_retryable = models.BooleanField(default=False)

    class Meta:
        db_table = "r2_upload_sessions"
        indexes = [
            models.Index(
                fields=["organization", "status"],
                name="r2_upload_org_status_idx",
            ),
            models.Index(
                fields=["user", "expires_at"],
                name="r2_upload_user_expiry_idx",
            ),
        ]
