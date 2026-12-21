from django.contrib.auth.models import AbstractBaseUser
from django.contrib.auth.models import PermissionsMixin
from django.db import models

from apps.accounts.managers import UserManager
from apps.common.models import BaseModel


class User(BaseModel, AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)

    first_name = models.CharField(max_length=100)

    last_name = models.CharField(max_length=100, blank=True)

    phone = models.CharField(max_length=20, blank=True)

    profile_image = models.ImageField(upload_to="users/profile/", blank=True, null=True)

    # Keep the Cloudinary FileField above as the legacy read reference. New
    # profile images use this provider-specific R2 object key.
    profile_image_r2_key = models.CharField(max_length=512, blank=True, default="")

    is_active = models.BooleanField(default=True)

    is_staff = models.BooleanField(default=False)

    objects = UserManager()

    USERNAME_FIELD = "email"

    REQUIRED_FIELDS = [
        "first_name",
    ]

    class Meta:
        db_table = "users"
        ordering = ["-created_at"]

    def __str__(self):
        return self.email

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


class ProfileImageUploadSession(BaseModel):
    """User-scoped verification record for a direct profile image upload."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"
        EXPIRED = "EXPIRED", "Expired"

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="profile_image_upload_sessions",
    )
    object_key = models.CharField(max_length=512, unique=True)
    # The writable upload key is never used as a profile reference.
    final_object_key = models.CharField(max_length=512, blank=True, default="")
    staging_is_private = models.BooleanField(default=False)
    processing_token = models.UUIDField(null=True, blank=True)
    processing_lease_expires_at = models.DateTimeField(null=True, blank=True)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    expected_size = models.PositiveBigIntegerField()
    actual_size = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    attached_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "profile_image_upload_sessions"
        indexes = [
            models.Index(
                fields=["user", "status"],
                name="profile_upload_user_status_idx",
            ),
        ]
