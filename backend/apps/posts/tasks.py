import logging
from datetime import timedelta

from cloudinary import uploader as cloudinary_uploader
from celery import shared_task
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.integrations.instagram.client import InstagramAPIClient
from apps.integrations.instagram.crypto import decrypt_token as decrypt_instagram_token
from apps.integrations.instagram.exceptions import InstagramAPIError
from apps.integrations.instagram.selectors import get_active_instagram_credential
from apps.social_accounts.models import SocialPlatform
from apps.activities.models import ActivityEventType, ActivitySource
from apps.activities.services import create_activity_log

from .models import MediaUploadSession, MediaUploadStatus, Post, PostPlatform, PostStatus
from .publishing.exceptions import MediaProcessingPending
from .publishing.facebook_video_story import FacebookStoryPending
from .publishing.registry import get_publisher

logger = logging.getLogger(__name__)

AMBIGUOUS_INSTAGRAM_PUBLISH_PREFIX = "Instagram publish outcome could not be confirmed."
AMBIGUOUS_INSTAGRAM_RECONCILIATION_WINDOW = timedelta(hours=24)
AMBIGUOUS_INSTAGRAM_RECONCILIATION_BATCH_SIZE = 100


def _pending_retry_countdown(exc, retries):
    """Use bounded exponential backoff only for provider rate limits."""
    if getattr(exc, "rate_limited", False):
        return min(60 * (2 ** max(retries, 0)), 15 * 60)
    return 30


def _pending_retry_limit_reached(task):
    """Return whether this pending operation has consumed its final retry."""
    return task.request.retries >= task.max_retries


def _mark_pending_target_failed(target_id):
    """Finish an exhausted resumable operation without discarding provider state."""
    with transaction.atomic():
        target = PostPlatform.objects.select_for_update().filter(
            id=target_id,
            is_deleted=False,
            status=PostStatus.PUBLISHING,
        ).first()
        if not target:
            return
        target.status = PostStatus.FAILED
        target.error_message = (
            "Instagram media processing did not complete before the retry limit. "
            "Retry publishing to resume the existing provider container."
        )
        target.save(update_fields=["status", "error_message", "updated_at"])
        create_activity_log(
            organization=target.post.organization,
            post=target.post,
            post_platform=target,
            event_type=ActivityEventType.POST_FAILED,
            source=ActivitySource.SYSTEM,
            metadata={
                "platform": target.platform,
                "attempt_count": target.attempt_count,
            },
            idempotency_key=(
                f"post-platform:{target.id}:failed:"
                f"{target.attempt_count}:{target.updated_at.isoformat()}"
            ),
        )


def _format_publish_error(exc):
    """Keep actionable provider details without logging credentials."""
    message = str(exc)
    payload = getattr(exc, "error_payload", None)

    if not isinstance(payload, dict):
        return message

    provider_error = payload.get("error")
    if not isinstance(provider_error, dict):
        return message

    provider_message = str(provider_error.get("message") or "").strip()
    provider_code = provider_error.get("code")

    if not provider_message:
        return message

    details = f"Provider error: {provider_message}"
    if provider_code is not None:
        details = f"{details} (code {provider_code})"

    return f"{message} {details}"


def _safe_instagram_error_fields(exc):
    """Extract only approved provider diagnostics for reconciliation logs."""
    payload = getattr(exc, "error_payload", None)
    provider_error = payload.get("error", {}) if isinstance(payload, dict) else {}
    provider_error = provider_error if isinstance(provider_error, dict) else {}
    return {
        "message": provider_error.get("message"),
        "code": provider_error.get("code"),
        "error_subcode": provider_error.get("error_subcode"),
        "fbtrace_id": provider_error.get("fbtrace_id"),
    }


def _update_post_status(post_id):
    targets = PostPlatform.objects.filter(post_id=post_id, is_deleted=False)
    statuses = set(targets.values_list("status", flat=True))
    if statuses == {PostStatus.PUBLISHED}:
        Post.objects.filter(id=post_id).update(status=PostStatus.PUBLISHED, published_at=timezone.now(), error_message="")
    elif PostStatus.PUBLISHED in statuses:
        Post.objects.filter(id=post_id).update(status=PostStatus.PARTIALLY_PUBLISHED)
    elif PostStatus.FAILED in statuses and PostStatus.PUBLISHING not in statuses:
        error_message = (
            targets.filter(status=PostStatus.FAILED)
            .exclude(error_message="")
            .values_list("error_message", flat=True)
            .first()
            or "One or more publishing targets failed."
        )
        Post.objects.filter(id=post_id).update(
            status=PostStatus.FAILED,
            error_message=error_message[:1000],
        )


@shared_task(bind=True, autoretry_for=(), max_retries=20)
def publish_post_task(self, post_id, target_id=None):
    """Publish a stored post once per destination; never logs provider secrets."""
    logger.info(
        "PUBLISH_TASK_START task_id=%s post_id=%s target_id=%s retry_count=%s",
        self.request.id,
        post_id,
        target_id,
        self.request.retries,
    )
    post = Post.objects.filter(id=post_id, is_deleted=False).first()
    if not post:
        logger.warning(
            "PUBLISH_TASK_POST_NOT_FOUND task_id=%s post_id=%s target_id=%s",
            self.request.id,
            post_id,
            target_id,
        )
        return
    # Target-specific Calendar dispatches must not be blocked by aggregate
    # parent state (for example, PARTIALLY_PUBLISHED after a sibling succeeds).
    if not target_id and post.status not in {PostStatus.PUBLISHING, PostStatus.SCHEDULED}:
        return
    targets = PostPlatform.objects.filter(
        post=post,
        is_deleted=False,
    )
    if target_id:
        targets = targets.filter(id=target_id)
    targets = targets.select_related("social_account", "social_account__connection")
    logger.info(
        "PUBLISH_TASK_TARGETS task_id=%s post_id=%s target_count=%s",
        self.request.id,
        post.id,
        targets.count(),
    )
    for target in targets:
        lock_key = f"posts:publish:{target.idempotency_key}"
        if not cache.add(lock_key, "1", timeout=30 * 60):
            logger.warning(
                "PUBLISH_TASK_LOCKED task_id=%s post_id=%s target_id=%s",
                self.request.id,
                post.id,
                target.id,
            )
            continue
        try:
            with transaction.atomic():
                target = (
                    PostPlatform.objects.select_for_update(of=("self",))
                    .select_related("post", "social_account", "social_account__connection")
                    .get(id=target.id)
                )
                if target.status in {
                    PostStatus.PUBLISHED,
                    PostStatus.FAILED,
                    PostStatus.UNRESOLVED,
                }:
                    continue
                # Unknown in-progress calls are not replayed automatically.
                # Instagram is the exception: media_publish is reached only
                # after provider_container_id is durably saved. Without that
                # ID, replaying can at most create an orphaned, unpublished
                # container; it cannot replay a published Instagram post.
                # This lets a pre-container MediaProcessingPending retry make
                # forward progress while retaining the guard for Facebook and
                # any other publisher whose external side effect is unknown.
                if (
                    target.status == PostStatus.PUBLISHING
                    and target.publish_started_at
                    and not target.provider_container_id
                    and not target.provider_state
                    and target.platform != SocialPlatform.INSTAGRAM
                ):
                    continue
                target.status = PostStatus.PUBLISHING
                target.publish_started_at = timezone.now()
                target.attempt_count += 1
                target.save(update_fields=["status", "publish_started_at", "attempt_count", "updated_at"])
                logger.info(
                    "PUBLISH_TARGET_STARTED task_id=%s post_id=%s target_id=%s platform=%s attempt_count=%s",
                    self.request.id,
                    post.id,
                    target.id,
                    target.platform,
                    target.attempt_count,
                )
            provider = (
                target.social_account.connection.provider
                if target.social_account.connection_id
                else "meta"
            )
            publisher = get_publisher(provider=provider)
            logger.info(
                "PUBLISH_PROVIDER_CALL_START task_id=%s post_id=%s target_id=%s platform=%s",
                self.request.id,
                post.id,
                target.id,
                target.platform,
            )
            result = publisher.publish(post_platform=target)
            logger.info(
                "PUBLISH_PROVIDER_CALL_SUCCESS task_id=%s post_id=%s target_id=%s platform=%s",
                self.request.id,
                post.id,
                target.id,
                target.platform,
            )
            facebook_story_media_type = "unknown"
            facebook_story_file_size = "unknown"
            facebook_story_duration = "unknown"
            is_facebook_story = (
                target.platform == SocialPlatform.FACEBOOK
                and target.content_type == "STORY"
            )
            if is_facebook_story:
                try:
                    story_media = target.post.media.filter(
                        is_deleted=False,
                    ).first()
                    if story_media:
                        facebook_story_media_type = story_media.media_type
                        facebook_story_file_size = story_media.file_size or "unknown"
                    metadata = (
                        MediaUploadSession.objects.filter(
                            attached_post_id=post.id,
                            media_type="VIDEO",
                            is_deleted=False,
                        )
                        .values_list("metadata", flat=True)
                        .first()
                        or {}
                    )
                    facebook_story_duration = metadata.get("duration") or "unknown"
                except Exception:
                    logger.debug(
                        "Facebook Story DB diagnostic fields unavailable. target_id=%s",
                        target.id,
                    )
                logger.info(
                    "FACEBOOK_STORY_DB_UPDATE target_id=%s platform=facebook "
                    "media_type=%s duration=%s file_size=%s operation=db_update event=begin",
                    target.id,
                    facebook_story_media_type,
                    facebook_story_duration,
                    facebook_story_file_size,
                )
            with transaction.atomic():
                target = PostPlatform.objects.select_for_update().get(id=target.id)
                target.status = PostStatus.PUBLISHED
                target.external_post_id = result["external_post_id"]
                target.provider_container_id = result.get("provider_container_id", target.provider_container_id)
                target.published_at = timezone.now()
                target.error_message = ""
                target.save(update_fields=["status", "external_post_id", "provider_container_id", "published_at", "error_message", "updated_at"])
                logger.info(
                    "PUBLISH_TARGET_DB_SUCCESS task_id=%s post_id=%s target_id=%s platform=%s",
                    self.request.id,
                    post.id,
                    target.id,
                    target.platform,
                )
                if is_facebook_story:
                    logger.info(
                        "FACEBOOK_STORY_DB_UPDATE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=db_update event=complete",
                        target.id,
                        facebook_story_media_type,
                        facebook_story_duration,
                        facebook_story_file_size,
                    )
                create_activity_log(
                    organization=target.post.organization,
                    post=target.post,
                    post_platform=target,
                    event_type=ActivityEventType.POST_PUBLISHED,
                    source=ActivitySource.SYSTEM,
                    metadata={"platform": target.platform},
                    idempotency_key=(
                        f"post-platform:{target.id}:published:"
                        f"{target.published_at.isoformat()}"
                    ),
                )
        except FacebookStoryPending:
            # The Story's durable state schedules its own target-specific recovery.
            continue
        except MediaProcessingPending as exc:
            logger.info(
                "Post target media is still processing. target_id=%s",
                target.id,
            )
            if _pending_retry_limit_reached(self):
                logger.warning(
                    "Post target media processing exhausted retries. target_id=%s",
                    target.id,
                )
                _mark_pending_target_failed(target.id)
                continue
            raise self.retry(
                exc=exc,
                countdown=_pending_retry_countdown(exc, self.request.retries),
            )
        except Exception as exc:
            logger.exception(
                "PUBLISH_TASK_EXCEPTION task_id=%s post_id=%s target_id=%s platform=%s exception_type=%s",
                self.request.id,
                post.id,
                target.id,
                target.platform,
                type(exc).__name__,
            )
            error_message = _format_publish_error(exc)
            if getattr(exc, "ambiguous_media_publish", False):
                logger.warning(
                    "Post target publishing outcome is unresolved. target_id=%s error=%s",
                    target.id,
                    error_message,
                )
                with transaction.atomic():
                    target = PostPlatform.objects.select_for_update().get(id=target.id)
                    if target.status == PostStatus.PUBLISHING:
                        target.status = PostStatus.UNRESOLVED
                        target.error_message = error_message[:1000]
                        target.save(update_fields=["status", "error_message", "updated_at"])
                continue
            logger.warning(
                "Post target publishing failed. target_id=%s error_type=%s error=%s",
                target.id,
                type(exc).__name__,
                error_message,
            )
            with transaction.atomic():
                target = PostPlatform.objects.select_for_update().get(id=target.id)
                target.status = PostStatus.FAILED
                target.error_message = error_message[:1000]
                target.save(update_fields=["status", "error_message", "updated_at"])
                create_activity_log(
                    organization=target.post.organization,
                    post=target.post,
                    post_platform=target,
                    event_type=ActivityEventType.POST_FAILED,
                    source=ActivitySource.SYSTEM,
                    metadata={
                        "platform": target.platform,
                        "attempt_count": target.attempt_count,
                    },
                    idempotency_key=(
                        f"post-platform:{target.id}:failed:"
                        f"{target.attempt_count}:{target.updated_at.isoformat()}"
                    ),
                )
        finally:
            cache.delete(lock_key)
    _update_post_status(post.id)


@shared_task
def reconcile_ambiguous_instagram_publishes_task():
    """Read-only reconciliation for bounded unresolved Instagram outcomes."""
    cutoff = timezone.now() - AMBIGUOUS_INSTAGRAM_RECONCILIATION_WINDOW
    target_ids = list(
        PostPlatform.objects.filter(
            is_deleted=False,
            platform=SocialPlatform.INSTAGRAM,
            status=PostStatus.UNRESOLVED,
            error_message__startswith=AMBIGUOUS_INSTAGRAM_PUBLISH_PREFIX,
            provider_container_id__gt="",
            updated_at__gte=cutoff,
        )
        .order_by("updated_at")
        .values_list("id", flat=True)[:AMBIGUOUS_INSTAGRAM_RECONCILIATION_BATCH_SIZE]
    )

    for target_id in target_ids:
        lock_key = f"posts:instagram-reconcile:{target_id}"
        if not cache.add(lock_key, "1", timeout=5 * 60):
            continue
        try:
            target = (
                PostPlatform.objects.select_related("post", "social_account")
                .filter(
                    id=target_id,
                    is_deleted=False,
                    platform=SocialPlatform.INSTAGRAM,
                    status=PostStatus.UNRESOLVED,
                    error_message__startswith=AMBIGUOUS_INSTAGRAM_PUBLISH_PREFIX,
                )
                .first()
            )
            if not target or not target.social_account or not target.provider_container_id:
                continue

            credential = get_active_instagram_credential(
                social_account=target.social_account,
            )
            if not credential:
                logger.warning(
                    "Instagram ambiguous publish reconciliation skipped without an active credential. "
                    "target_id=%s container_id=%s",
                    target.id,
                    target.provider_container_id,
                )
                continue

            api = InstagramAPIClient()
            try:
                state = api.graph_get(
                    target.provider_container_id,
                    access_token=decrypt_instagram_token(
                        credential.encrypted_access_token,
                    ),
                    params={"fields": "status_code"},
                )
            except InstagramAPIError as exc:
                diagnostics = _safe_instagram_error_fields(exc)
                logger.warning(
                    "Instagram ambiguous publish reconciliation request failed. "
                    "target_id=%s container_id=%s http_status=%s message=%s "
                    "code=%s error_subcode=%s fbtrace_id=%s",
                    target.id,
                    target.provider_container_id,
                    exc.status_code,
                    diagnostics["message"],
                    diagnostics["code"],
                    diagnostics["error_subcode"],
                    diagnostics["fbtrace_id"],
                )
                continue

            status_code = state.get("status_code") if isinstance(state, dict) else None
            logger.info(
                "Instagram ambiguous publish reconciliation status. target_id=%s "
                "container_id=%s http_status=%s status_code=%s",
                target.id,
                target.provider_container_id,
                getattr(api, "last_response_status_code", None),
                status_code,
            )

            if status_code != "PUBLISHED":
                continue

            with transaction.atomic():
                target = PostPlatform.objects.select_for_update().filter(
                    id=target.id,
                    is_deleted=False,
                    platform=SocialPlatform.INSTAGRAM,
                    status=PostStatus.UNRESOLVED,
                    error_message__startswith=AMBIGUOUS_INSTAGRAM_PUBLISH_PREFIX,
                ).first()
                if not target:
                    continue
                if status_code == "PUBLISHED":
                    target.status = PostStatus.PUBLISHED
                    target.published_at = timezone.now()
                    target.error_message = ""
                    target.save(update_fields=[
                        "status",
                        "published_at",
                        "error_message",
                        "updated_at",
                    ])
                    create_activity_log(
                        organization=target.post.organization,
                        post=target.post,
                        post_platform=target,
                        event_type=ActivityEventType.POST_PUBLISHED,
                        source=ActivitySource.SYSTEM,
                        metadata={"platform": target.platform},
                        idempotency_key=(
                            f"post-platform:{target.id}:published:"
                            f"{target.published_at.isoformat()}"
                        ),
                    )
            _update_post_status(target.post_id)
        finally:
            cache.delete(lock_key)


@shared_task
def recover_facebook_video_stories_task():
    """Dispatch due Story checks from durable state, including abandoned claims."""
    now = timezone.now()
    due = PostPlatform.objects.filter(
        is_deleted=False, post__is_deleted=False,
        platform=SocialPlatform.FACEBOOK, content_type="STORY",
        status=PostStatus.PUBLISHING,
        provider_state__facebook_video_story__next_attempt_at__lte=now.isoformat(),
    ).filter(
        Q(provider_state__facebook_video_story__dispatch_until__isnull=True)
        | Q(provider_state__facebook_video_story__dispatch_until__lte=now.isoformat())
    ).values_list("pk", flat=True)[:100]
    dispatched = 0
    for target_id in list(due):
        with transaction.atomic():
            target = PostPlatform.objects.select_for_update(skip_locked=True).filter(
                pk=target_id, status=PostStatus.PUBLISHING, is_deleted=False,
            ).first()
            if not target:
                continue
            provider_state = dict(target.provider_state or {})
            story = dict(provider_state.get("facebook_video_story") or {})
            if not story.get("next_attempt_at") or story["next_attempt_at"] > now.isoformat():
                continue
            if story.get("dispatch_until") and story["dispatch_until"] > now.isoformat():
                continue
            story["dispatch_until"] = (now + timedelta(seconds=60)).isoformat()
            provider_state["facebook_video_story"] = story
            target.provider_state = provider_state
            target.save(update_fields=["provider_state", "updated_at"])
            post_id = target.post_id
        try:
            publish_post_task.delay(str(post_id), str(target_id))
            dispatched += 1
        except Exception as exc:
            logger.warning("Facebook Story recovery dispatch failed target_id=%s error_type=%s",
                           target_id, type(exc).__name__)
    return dispatched


@shared_task
def dispatch_due_posts_task():
    """Claim due scheduled posts and route them through the same publisher."""
    # Retain the post-level path only for legacy scheduled posts whose
    # destinations do not yet carry target-level schedules. New schedules are
    # claimed exclusively by the target loop below.
    due = Post.objects.filter(
        is_deleted=False,
        organization__is_deleted=False,
        status=PostStatus.SCHEDULED,
        scheduled_at__lte=timezone.now(),
    ).exclude(
        platforms__is_deleted=False,
        platforms__status=PostStatus.SCHEDULED,
    ).values_list("id", flat=True)[:100]
    for post_id in due:
        with transaction.atomic():
            post = Post.objects.select_for_update(skip_locked=True).filter(
                id=post_id,
                status=PostStatus.SCHEDULED,
                organization__is_deleted=False,
            ).first()
            if not post:
                continue
            post.status = PostStatus.PUBLISHING
            post.save(update_fields=["status", "updated_at"])
        publish_post_task.delay(str(post_id))

    # Calendar may schedule a single PostPlatform destination. These use the
    # same publisher task, constrained to the claimed target.
    due_target_ids = (
        PostPlatform.objects.filter(
            is_deleted=False,
            status=PostStatus.SCHEDULED,
            scheduled_at__lte=timezone.now(),
            post__is_deleted=False,
            post__organization__is_deleted=False,
        )
        .values_list("id", flat=True)[:100]
    )
    for target_id in due_target_ids:
        with transaction.atomic():
            target = (
                PostPlatform.objects.select_for_update(skip_locked=True)
                .filter(
                    id=target_id,
                    is_deleted=False,
                    status=PostStatus.SCHEDULED,
                )
                .first()
            )
            if not target:
                continue
            post = Post.objects.select_for_update().filter(
                id=target.post_id,
                is_deleted=False,
                organization__is_deleted=False,
            ).first()
            if not post:
                continue
            target.status = PostStatus.PUBLISHING
            target.save(update_fields=["status", "updated_at"])
            if post.status != PostStatus.PUBLISHING:
                post.status = PostStatus.PUBLISHING
                post.save(update_fields=["status", "updated_at"])
        publish_post_task.delay(str(post.id), str(target.id))


@shared_task
def cleanup_expired_media_upload_sessions_task():
    """Expire abandoned direct uploads and remove their Cloudinary assets."""
    session_ids = list(MediaUploadSession.objects.filter(
        is_deleted=False,
        expires_at__lt=timezone.now(),
        attached_post__isnull=True,
        status__in=[
            MediaUploadStatus.CREATED,
            MediaUploadStatus.UPLOADING,
            MediaUploadStatus.PROCESSING,
            MediaUploadStatus.FAILED,
            MediaUploadStatus.READY,
            MediaUploadStatus.EXPIRED,
        ],
    ).values_list("id", flat=True)[:100])
    cleaned = 0
    for session_id in session_ids:
        with transaction.atomic():
            session = (
                MediaUploadSession.objects.select_for_update()
                .filter(
                    id=session_id,
                    is_deleted=False,
                    organization__is_deleted=False,
                    expires_at__lt=timezone.now(),
                    attached_post__isnull=True,
                    status__in=[
                        MediaUploadStatus.CREATED,
                        MediaUploadStatus.UPLOADING,
                        MediaUploadStatus.PROCESSING,
                        MediaUploadStatus.FAILED,
                        MediaUploadStatus.READY,
                        MediaUploadStatus.EXPIRED,
                    ],
                )
                .first()
            )
            if not session:
                continue

            try:
                result = cloudinary_uploader.destroy(
                    session.cloudinary_public_id,
                    invalidate=True,
                    resource_type=session.cloudinary_resource_type,
                    type="upload",
                )
            except Exception as exc:
                logger.warning(
                    "media_upload_cleanup_failed",
                    extra={
                        "session_id": str(session.id),
                        "organization_id": session.organization_id,
                        "error_type": type(exc).__name__,
                    },
                    exc_info=True,
                )
                continue

            if result.get("result") not in {"ok", "not found"}:
                logger.warning(
                    "media_upload_cleanup_not_confirmed",
                    extra={
                        "session_id": str(session.id),
                        "organization_id": session.organization_id,
                        "cloudinary_result": result.get("result"),
                    },
                )
                continue

            session.status = MediaUploadStatus.EXPIRED
            session.error_message = "The media upload session expired before finalization."
            session.save(update_fields=["status", "error_message", "updated_at"])
            cleaned += 1
    return cleaned
