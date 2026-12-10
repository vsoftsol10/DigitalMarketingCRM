from django.conf import settings
from django.db import models


class AICaptionIdempotencyRecord(models.Model):
    """Short-lived replay and in-progress state for AI caption requests.

    Client keys and request payloads are stored only as SHA-256 digests. A
    successful response is retained for one day so a timed-out browser can
    safely retrieve the completed result by repeating the same request.
    """

    class State(models.TextChoices):
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ai_caption_idempotency_records",
    )
    scope = models.CharField(max_length=40, default="ai_caption_chat")
    key_digest = models.CharField(max_length=64)
    payload_digest = models.CharField(max_length=64)
    state = models.CharField(
        max_length=12,
        choices=State.choices,
        default=State.PROCESSING,
    )
    response_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "scope", "key_digest"),
                name="uniq_ai_cap_idem_key",
            ),
        ]
