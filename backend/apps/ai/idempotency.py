"""Database-backed idempotency for the synchronous AI caption chat endpoint."""

import hashlib
import json
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from .models import AICaptionIdempotencyRecord

IDEMPOTENCY_SCOPE = "ai_caption_chat"
# Completed responses are replayable for one day. A PROCESSING row left by a
# hard worker crash also remains protective until this expiry; this bounds
# retention but cannot make a remote provider call exactly-once.
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
EXPIRED_RECORD_CLEANUP_LIMIT = 100


class InvalidIdempotencyKey(ValueError):
    """The supplied client key is not a UUID."""


class IdempotencyPayloadConflict(Exception):
    """A key was reused for a different logical request."""


class IdempotencyRequestInProgress(Exception):
    """The matching request is still executing in another request worker."""


def normalize_idempotency_key(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise InvalidIdempotencyKey
    try:
        return UUID(value).hex
    except (ValueError, AttributeError, TypeError):
        raise InvalidIdempotencyKey from None


def _digest_json(value):
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def caption_payload_digest(validated_data):
    """Hash the effective provider input without storing prompts or image data."""
    images = validated_data.get("normalized_images") or []
    if not images and validated_data.get("image_bytes") is not None:
        images = [{
            "image_bytes": validated_data["image_bytes"],
            "image_mime_type": validated_data.get("image_mime_type"),
        }]

    image_digests = [
        {
            "mime_type": item["image_mime_type"],
            "sha256": hashlib.sha256(item["image_bytes"]).hexdigest(),
        }
        for item in images
    ]
    payload = {
        "message": validated_data.get("message", ""),
        "messages": validated_data.get("messages", []),
        "hashtag_count": validated_data.get("hashtag_count"),
        "previous_result": validated_data.get("previous_result"),
        "images": image_digests,
    }
    return _digest_json(payload)


def _remove_expired_records(now):
    expired_ids = list(
        AICaptionIdempotencyRecord.objects
        .filter(expires_at__lte=now)
        .order_by("expires_at")
        .values_list("pk", flat=True)[:EXPIRED_RECORD_CLEANUP_LIMIT]
    )
    if expired_ids:
        AICaptionIdempotencyRecord.objects.filter(pk__in=expired_ids).delete()


def claim_caption_request(*, user, key, payload_digest):
    """Atomically claim a request or return its completed response.

    The database uniqueness constraint arbitrates concurrent inserts across
    application workers. Provider work is performed only after this short
    transaction has committed.
    """
    now = timezone.now()
    key_digest = hashlib.sha256(key.encode("ascii")).hexdigest()
    lookup = {
        "user": user,
        "scope": IDEMPOTENCY_SCOPE,
        "key_digest": key_digest,
    }

    with transaction.atomic():
        _remove_expired_records(now)
        record, created = AICaptionIdempotencyRecord.objects.get_or_create(
            **lookup,
            defaults={
                "payload_digest": payload_digest,
                "state": AICaptionIdempotencyRecord.State.PROCESSING,
                "expires_at": now + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS),
            },
        )
        if created:
            return record, "claimed"

        record = AICaptionIdempotencyRecord.objects.select_for_update().get(
            pk=record.pk
        )
        if record.expires_at <= now:
            record.payload_digest = payload_digest
            record.state = AICaptionIdempotencyRecord.State.PROCESSING
            record.response_data = None
            record.expires_at = now + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS)
            record.save(update_fields=(
                "payload_digest", "state", "response_data", "expires_at", "updated_at",
            ))
            return record, "claimed"

        if record.payload_digest != payload_digest:
            raise IdempotencyPayloadConflict
        if record.state == AICaptionIdempotencyRecord.State.COMPLETED:
            return record, "completed"
        if record.state == AICaptionIdempotencyRecord.State.FAILED:
            record.state = AICaptionIdempotencyRecord.State.PROCESSING
            record.response_data = None
            record.expires_at = now + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS)
            record.save(update_fields=("state", "response_data", "expires_at", "updated_at"))
            return record, "claimed"
        raise IdempotencyRequestInProgress


def mark_caption_request_completed(record, response_data):
    record.state = AICaptionIdempotencyRecord.State.COMPLETED
    record.response_data = response_data
    record.expires_at = timezone.now() + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS)
    record.save(update_fields=("state", "response_data", "expires_at", "updated_at"))


def mark_caption_request_failed(record):
    """Make a failed request key immediately reusable for an explicit retry."""
    AICaptionIdempotencyRecord.objects.filter(
        pk=record.pk,
        state=AICaptionIdempotencyRecord.State.PROCESSING,
    ).update(
        state=AICaptionIdempotencyRecord.State.FAILED,
        response_data=None,
        expires_at=timezone.now() + timedelta(seconds=IDEMPOTENCY_TTL_SECONDS),
        updated_at=timezone.now(),
    )
