import json
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

from django.utils import timezone

from apps.integrations.instagram.client import InstagramAPIClient
from apps.integrations.instagram.crypto import decrypt_token as decrypt_instagram_token
from apps.integrations.instagram.exceptions import InstagramAPIError
from apps.integrations.instagram.selectors import get_active_instagram_credential
from apps.integrations.meta.client import MetaAPIClient
from apps.integrations.meta.credentials import MetaCredentialService
from apps.integrations.meta.exceptions import MetaAPIError

from .base import BasePublisher
from .exceptions import (
    MediaProcessingPending,
    ProviderPublishingError,
    PublishingValidationError,
)
from ..facebook_image_optimization import (
    facebook_image_needs_optimization,
    optimized_facebook_image,
)
from ..media_access import PostMediaAccess


logger = logging.getLogger(__name__)
FACEBOOK_UNPUBLISHED_PHOTO_MAX_AGE = timedelta(hours=23)


class MetaPublisher(BasePublisher):
    """Publish one destination without duplicating credential management."""

    def publish(self, *, post_platform):
        account = post_platform.social_account
        if not account:
            raise PublishingValidationError("Social account is required for publishing.")
        if account.platform == "facebook":
            return self.publish_facebook(post_platform=post_platform)
        if account.platform == "instagram":
            return self.publish_instagram(post_platform=post_platform)
        raise PublishingValidationError("Meta supports Facebook and Instagram only.")

    @staticmethod
    def _media(post_platform):
        media = list(post_platform.post.media.filter(is_deleted=False).order_by("sort_order"))
        if not media or any(
            not MetaPublisher._media_access(item).url.startswith("https://")
            for item in media
        ):
            raise PublishingValidationError("Publishing requires secure, public media URLs.")
        return media

    @staticmethod
    def _media_access(media):
        """Use the model accessor, falling back to the historical FileField shape."""
        access = getattr(media, "media_access", None)
        return access if access is not None else PostMediaAccess(media)

    @staticmethod
    def _facebook_carousel_media_identity(media, index):
        media_id = getattr(media, "pk", None) or getattr(media, "id", None)
        if media_id is None:
            raise PublishingValidationError(
                "Facebook carousel media must have a stored media identifier."
            )
        return {
            "post_media_id": str(media_id),
            "sort_order": getattr(media, "sort_order", index),
        }

    @staticmethod
    def _save_facebook_carousel_state(post_platform, carousel_state):
        provider_state = getattr(post_platform, "provider_state", None)
        provider_state = dict(provider_state) if isinstance(provider_state, dict) else {}
        provider_state["facebook_carousel"] = carousel_state
        post_platform.provider_state = provider_state
        post_platform.save(update_fields=["provider_state", "updated_at"])

    @staticmethod
    def _facebook_carousel_saved_photo_id(saved_photo):
        if not isinstance(saved_photo, dict):
            return ""
        photo_id = saved_photo.get("photo_id")
        if not isinstance(photo_id, (str, int)) or isinstance(photo_id, bool):
            return ""
        photo_id = str(photo_id).strip()
        if not photo_id:
            return ""

        confirmed_at = saved_photo.get("confirmed_at")
        if not isinstance(confirmed_at, str):
            return ""
        try:
            confirmed_at = datetime.fromisoformat(confirmed_at)
        except ValueError:
            return ""
        if confirmed_at.tzinfo is None:
            return ""
        age = timezone.now() - confirmed_at
        if age < timedelta(0) or age >= FACEBOOK_UNPUBLISHED_PHOTO_MAX_AGE:
            return ""
        return photo_id

    @staticmethod
    def _facebook_carousel_error_diagnostics(exc):
        payload = getattr(exc, "error_payload", None)
        error = payload.get("error") if isinstance(payload, dict) else None
        error = error if isinstance(error, dict) else {}

        def safe_code(value):
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, str) and re.fullmatch(r"\d{1,12}", value):
                return value
            return None

        trace = error.get("fbtrace_id")
        if not isinstance(trace, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", trace):
            trace = None
        return safe_code(error.get("code")), safe_code(error.get("error_subcode")), trace

    @staticmethod
    def _ambiguous_facebook_carousel_error(message):
        error = ProviderPublishingError(message)
        error.ambiguous_media_publish = True
        return error

    @staticmethod
    def _facebook_carousel_error_is_definitive(exc):
        status_code = getattr(exc, "status_code", None)
        return (
            isinstance(exc, MetaAPIError)
            and isinstance(status_code, int)
            and 400 <= status_code < 500
            and bool(getattr(exc, "error_payload", None))
        )

    @staticmethod
    def _instagram_media_url(media):
        """Return an Instagram-fetchable URL for the media provider."""

        url = MetaPublisher._media_access(media).url

        if media.media_type != "IMAGE":
            return url

        parsed = urlsplit(url)
        filename = parsed.path.rsplit("/", 1)[-1]
        if "." in filename:
            return url

        mime_type = (media.mime_type or "").lower()
        extension = {
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }.get(mime_type, "jpg")

        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                f"{parsed.path}.{extension}",
                parsed.query,
                parsed.fragment,
            )
        )

    @staticmethod
    def _retry_unavailable_instagram_image(exc):
        """Route Meta's transient image-fetch rejection through existing retry."""

        error = getattr(exc, "error_payload", {}).get("error", {})
        if str(error.get("code")) == "9004":
            raise MediaProcessingPending(
                "Instagram image media is not available for processing yet."
            ) from exc
        raise exc

    @staticmethod
    def _instagram_diagnostic_fields(payload):
        """Return only allowlisted, non-sensitive provider diagnostics."""
        payload = payload if isinstance(payload, dict) else {}
        provider_error = payload.get("error")
        provider_error = provider_error if isinstance(provider_error, dict) else {}

        def value(field):
            return payload.get(field, provider_error.get(field))

        return {
            "message": value("message"),
            "code": value("code"),
            "error_subcode": value("error_subcode"),
            "type": value("type"),
            "fbtrace_id": value("fbtrace_id"),
        }

    @classmethod
    def _log_instagram_container_status(cls, *, post_platform, api, state):
        diagnostics = cls._instagram_diagnostic_fields(state)
        logger.info(
            "Instagram container status target_id=%s container_id=%s http_status=%s "
            "status_code=%s status=%s message=%s code=%s error_subcode=%s "
            "type=%s fbtrace_id=%s",
            getattr(post_platform, "id", None),
            getattr(post_platform, "provider_container_id", None),
            getattr(api, "last_response_status_code", None),
            state.get("status_code") if isinstance(state, dict) else None,
            state.get("status") if isinstance(state, dict) else None,
            diagnostics["message"],
            diagnostics["code"],
            diagnostics["error_subcode"],
            diagnostics["type"],
            diagnostics["fbtrace_id"],
        )

    @classmethod
    def _log_instagram_media_publish_failure(cls, *, post_platform, exc):
        diagnostics = cls._instagram_diagnostic_fields(
            getattr(exc, "error_payload", None),
        )
        logger.warning(
            "Instagram media_publish failed target_id=%s container_id=%s http_status=%s "
            "message=%s code=%s error_subcode=%s type=%s fbtrace_id=%s "
            "usage_diagnostics=%s",
            getattr(post_platform, "id", None),
            getattr(post_platform, "provider_container_id", None),
            getattr(exc, "status_code", None),
            diagnostics["message"],
            diagnostics["code"],
            diagnostics["error_subcode"],
            diagnostics["type"],
            diagnostics["fbtrace_id"],
            getattr(exc, "usage_diagnostics", {}),
        )

    def publish_facebook(self, *, post_platform):
        account = post_platform.social_account
        token = MetaCredentialService.get_access_token(social_account=account)
        media, api, caption = self._media(post_platform), MetaAPIClient(), post_platform.post.caption
        content_type = (post_platform.content_type or "POST").upper()
        reel_video_id = None
        if content_type == "REEL":
            if len(media) != 1 or media[0].media_type != "VIDEO":
                raise PublishingValidationError("Facebook Reels require exactly one video.")
            reel_media = media[0]
            started = api.post(
                f"/{account.platform_account_id}/video_reels",
                access_token=token,
                data={"upload_phase": "START"},
            )
            video_id = started.get("video_id")
            upload_url = started.get("upload_url")
            if not video_id or not upload_url:
                raise ProviderPublishingError(
                    "Facebook did not return a Reel upload session."
                )
            reel_video_id = str(video_id)
            reel_access = self._media_access(reel_media)
            reel_file = reel_access.open("rb")
            try:
                reel_file_size = reel_media.file_size
                if not reel_file_size:
                    reel_file_size = reel_access.size
                api.upload_reel_video(
                    upload_url,
                    access_token=token,
                    video_file=reel_file,
                    file_size=reel_file_size,
                )
            finally:
                reel_access.close()
            result = api.post(
                f"/{account.platform_account_id}/video_reels",
                access_token=token,
                data={
                    "upload_phase": "FINISH",
                    "video_id": str(video_id),
                    "video_state": "PUBLISHED",
                    "description": caption,
                },
            )
        elif content_type == "STORY":
            if len(media) != 1:
                raise PublishingValidationError(
                    "Facebook Stories require exactly one media file."
                )
            if media[0].media_type == "VIDEO":
                story_media = media[0]
                operation = "start_request"
                file_size = story_media.file_size
                duration = getattr(story_media, "duration", None) or "unknown"
                try:
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=start_begin",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    started = api.post(
                        f"/{account.platform_account_id}/video_stories",
                        access_token=token,
                        data={"upload_phase": "START"},
                    )
                    video_id = started.get("video_id")
                    upload_url = started.get("upload_url")
                    if not video_id or not upload_url:
                        raise ProviderPublishingError(
                            "Facebook did not return a Story video upload session."
                        )
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "event=start_complete http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        getattr(api, "last_response_status_code", None),
                    )

                    operation = "media_file_open"
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=begin",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    story_access = self._media_access(story_media)
                    video_file = story_access.open("rb")
                    if not file_size:
                        file_size = story_access.size
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=complete",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    try:
                        operation = "binary_upload"
                        logger.info(
                            "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                            "media_type=%s duration=%s file_size=%s operation=%s event=begin",
                            getattr(post_platform, "id", None),
                            story_media.media_type,
                            duration,
                            file_size,
                            operation,
                        )
                        api.upload_reel_video(
                            upload_url,
                            access_token=token,
                            video_file=video_file,
                            file_size=file_size,
                        )
                        logger.info(
                            "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                            "media_type=%s duration=%s file_size=%s operation=%s "
                            "event=complete http_status=%s",
                            getattr(post_platform, "id", None),
                            story_media.media_type,
                            duration,
                            file_size,
                            operation,
                            getattr(api, "last_response_status_code", None),
                        )
                    finally:
                        story_access.close()

                    operation = "finish_request"
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=begin",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    result = api.post(
                        f"/{account.platform_account_id}/video_stories",
                        access_token=token,
                        data={
                            "upload_phase": "FINISH",
                            "video_id": str(video_id),
                            "video_state": "PUBLISHED",
                        },
                    )
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "event=complete http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        getattr(api, "last_response_status_code", None),
                    )
                except Exception as exc:
                    logger.exception(
                        "FACEBOOK_STORY_STAGE_FAILURE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "exception_class=%s http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        type(exc).__name__,
                        getattr(exc, "status_code", None)
                        or getattr(api, "last_response_status_code", None),
                    )
                    raise
            elif media[0].media_type != "IMAGE":
                raise PublishingValidationError(
                    "Facebook Stories require an image or video media file."
                )
            else:
                story_media = media[0]
                operation = "photo_upload"
                file_size = story_media.file_size
                duration = getattr(story_media, "duration", None) or "n/a"
                try:
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=begin",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    uploaded = api.post(
                        f"/{account.platform_account_id}/photos",
                        access_token=token,
                        data={"url": self._media_access(story_media).url, "published": "false"},
                    )
                    photo_id = uploaded.get("id")
                    if not photo_id:
                        raise ProviderPublishingError(
                            "Facebook did not return a Story photo ID."
                        )
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "event=complete http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        getattr(api, "last_response_status_code", None),
                    )
                    operation = "story_publish"
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s event=begin",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                    )
                    result = api.post(
                        f"/{account.platform_account_id}/photo_stories",
                        access_token=token,
                        data={"photo_id": str(photo_id)},
                    )
                    logger.info(
                        "FACEBOOK_STORY_STAGE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "event=complete http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        getattr(api, "last_response_status_code", None),
                    )
                except Exception as exc:
                    logger.exception(
                        "FACEBOOK_STORY_STAGE_FAILURE target_id=%s platform=facebook "
                        "media_type=%s duration=%s file_size=%s operation=%s "
                        "exception_class=%s http_status=%s",
                        getattr(post_platform, "id", None),
                        story_media.media_type,
                        duration,
                        file_size,
                        operation,
                        type(exc).__name__,
                        getattr(exc, "status_code", None)
                        or getattr(api, "last_response_status_code", None),
                    )
                    raise
        elif len(media) == 1 and media[0].media_type == "IMAGE":
            image = media[0]
            image_access = self._media_access(image)
            if facebook_image_needs_optimization(image, image_access.size):
                with optimized_facebook_image(image) as optimized_image:
                    result = api.upload_page_photo(
                        account.platform_account_id,
                        access_token=token,
                        caption=caption,
                        image_file=optimized_image.file,
                        file_size=optimized_image.size,
                    )
            else:
                result = api.post(
                    f"/{account.platform_account_id}/photos",
                    access_token=token,
                    data={"url": image_access.url, "caption": caption},
                )
        elif len(media) == 1 and media[0].media_type == "VIDEO":
            result = api.post(f"/{account.platform_account_id}/videos", access_token=token,
                              data={"file_url": self._media_access(media[0]).url, "description": caption})
        elif all(item.media_type == "IMAGE" for item in media):
            media_identity = [
                self._facebook_carousel_media_identity(item, index)
                for index, item in enumerate(media)
            ]
            existing_provider_state = getattr(post_platform, "provider_state", None)
            existing_provider_state = (
                existing_provider_state
                if isinstance(existing_provider_state, dict)
                else {}
            )
            carousel_state = existing_provider_state.get("facebook_carousel")
            state_is_valid = (
                isinstance(carousel_state, dict)
                and carousel_state.get("media") == media_identity
                and isinstance(carousel_state.get("photos"), list)
                and len(carousel_state["photos"]) == len(media)
                and all(
                    isinstance(saved, dict)
                    and saved.get("post_media_id") == identity["post_media_id"]
                    and saved.get("sort_order") == identity["sort_order"]
                    for saved, identity in zip(
                        carousel_state["photos"],
                        media_identity,
                    )
                )
            )
            if not state_is_valid:
                if isinstance(carousel_state, dict) and (
                    carousel_state.get("in_flight")
                    or carousel_state.get("feed_post_id")
                ):
                    raise self._ambiguous_facebook_carousel_error(
                        "Saved Facebook carousel state no longer matches the attached "
                        "media; reconcile the previous provider operation before retrying."
                    )
                carousel_state = {
                    "media": media_identity,
                    "photos": [
                        {**identity, "photo_id": None}
                        for identity in media_identity
                    ],
                    "in_flight": None,
                    "feed_post_id": None,
                }
                self._save_facebook_carousel_state(
                    post_platform,
                    carousel_state,
                )

            saved_feed_id = carousel_state.get("feed_post_id")
            if isinstance(saved_feed_id, (str, int)) and not isinstance(saved_feed_id, bool):
                saved_feed_id = str(saved_feed_id).strip()
            else:
                saved_feed_id = ""
            if saved_feed_id:
                return {"external_post_id": saved_feed_id}
            if carousel_state.get("in_flight"):
                in_flight = carousel_state["in_flight"]
                phase = in_flight.get("phase", "unknown") if isinstance(in_flight, dict) else "unknown"
                logger.warning(
                    "FACEBOOK_CAROUSEL_AMBIGUOUS_RESUME target_id=%s stage=%s",
                    getattr(post_platform, "id", None),
                    phase,
                )
                raise self._ambiguous_facebook_carousel_error(
                    "Facebook carousel publishing has an unresolved provider operation; "
                    "reconcile it before retrying."
                )

            attachments = []
            for index, item in enumerate(media):
                saved_photo = carousel_state["photos"][index]
                photo_id = self._facebook_carousel_saved_photo_id(saved_photo)

                if not photo_id:
                    access = self._media_access(item)
                    provider = str(
                        getattr(access, "provider", None)
                        or getattr(item, "storage_provider", "unknown")
                    )
                    original_size = access.size
                    media_url = access.url
                    mime_type = str(getattr(item, "mime_type", "") or "").lower()
                    optimize = facebook_image_needs_optimization(item, original_size)
                    logger.info(
                        "FACEBOOK_CAROUSEL_IMAGE_UPLOAD target_id=%s image_index=%s "
                        "provider=%s mime_type=%s original_size_bytes=%s "
                        "optimized_size_bytes=%s stage=%s",
                        getattr(post_platform, "id", None),
                        index + 1,
                        provider,
                        mime_type,
                        original_size,
                        None,
                        "optimization_start" if optimize else "url_upload_start",
                    )

                    if optimize:
                        with optimized_facebook_image(item) as optimized_image:
                            carousel_state["in_flight"] = {
                                "phase": "photo_upload",
                                "post_media_id": media_identity[index]["post_media_id"],
                                "image_index": index,
                            }
                            self._save_facebook_carousel_state(
                                post_platform,
                                carousel_state,
                            )
                            try:
                                uploaded = api.upload_page_photo(
                                    account.platform_account_id,
                                    access_token=token,
                                    caption=None,
                                    image_file=optimized_image.file,
                                    file_size=optimized_image.size,
                                    published=False,
                                )
                            except Exception as exc:
                                code, subcode, fbtrace_id = (
                                    self._facebook_carousel_error_diagnostics(exc)
                                )
                                logger.warning(
                                    "FACEBOOK_CAROUSEL_IMAGE_UPLOAD target_id=%s "
                                    "image_index=%s provider=%s original_size_bytes=%s "
                                    "optimized_size_bytes=%s stage=photo_upload_failed "
                                    "error_type=%s error_code=%s error_subcode=%s "
                                    "fbtrace_id=%s",
                                    getattr(post_platform, "id", None),
                                    index + 1,
                                    provider,
                                    original_size,
                                    optimized_image.size,
                                    type(exc).__name__,
                                    code,
                                    subcode,
                                    fbtrace_id,
                                )
                                if self._facebook_carousel_error_is_definitive(exc):
                                    carousel_state["in_flight"] = None
                                    self._save_facebook_carousel_state(
                                        post_platform,
                                        carousel_state,
                                    )
                                    raise
                                raise self._ambiguous_facebook_carousel_error(
                                    "Facebook carousel photo upload outcome could not be "
                                    "confirmed; reconcile before retrying."
                                ) from exc
                    else:
                        carousel_state["in_flight"] = {
                            "phase": "photo_upload",
                            "post_media_id": media_identity[index]["post_media_id"],
                            "image_index": index,
                        }
                        self._save_facebook_carousel_state(
                            post_platform,
                            carousel_state,
                        )
                        try:
                            uploaded = api.post(
                                f"/{account.platform_account_id}/photos",
                                access_token=token,
                                data={"url": media_url, "published": "false"},
                            )
                        except Exception as exc:
                            code, subcode, fbtrace_id = (
                                self._facebook_carousel_error_diagnostics(exc)
                            )
                            logger.warning(
                                "FACEBOOK_CAROUSEL_IMAGE_UPLOAD target_id=%s "
                                "image_index=%s provider=%s original_size_bytes=%s "
                                "optimized_size_bytes=%s stage=photo_upload_failed "
                                "error_type=%s error_code=%s error_subcode=%s "
                                "fbtrace_id=%s",
                                getattr(post_platform, "id", None),
                                index + 1,
                                provider,
                                original_size,
                                None,
                                type(exc).__name__,
                                code,
                                subcode,
                                fbtrace_id,
                            )
                            if self._facebook_carousel_error_is_definitive(exc):
                                carousel_state["in_flight"] = None
                                self._save_facebook_carousel_state(
                                    post_platform,
                                    carousel_state,
                                )
                                raise
                            raise self._ambiguous_facebook_carousel_error(
                                "Facebook carousel photo upload outcome could not be "
                                "confirmed; reconcile before retrying."
                            ) from exc

                    photo_id = uploaded.get("id") if isinstance(uploaded, dict) else None
                    if (
                        not isinstance(photo_id, (str, int))
                        or isinstance(photo_id, bool)
                        or not str(photo_id).strip()
                    ):
                        logger.warning(
                            "FACEBOOK_CAROUSEL_IMAGE_UPLOAD target_id=%s image_index=%s "
                            "provider=%s original_size_bytes=%s optimized_size_bytes=%s "
                            "stage=photo_id_missing",
                            getattr(post_platform, "id", None),
                            index + 1,
                            provider,
                            original_size,
                            optimized_image.size if optimize else None,
                        )
                        raise self._ambiguous_facebook_carousel_error(
                            "Facebook did not return a carousel photo ID; reconcile "
                            "before retrying."
                        )

                    photo_id = str(photo_id)
                    saved_photo["photo_id"] = photo_id
                    saved_photo["confirmed_at"] = timezone.now().isoformat()
                    carousel_state["in_flight"] = None
                    self._save_facebook_carousel_state(
                        post_platform,
                        carousel_state,
                    )
                    logger.info(
                        "FACEBOOK_CAROUSEL_IMAGE_UPLOAD target_id=%s image_index=%s "
                        "provider=%s original_size_bytes=%s optimized_size_bytes=%s "
                        "stage=photo_uploaded",
                        getattr(post_platform, "id", None),
                        index + 1,
                        provider,
                        original_size,
                        optimized_image.size if optimize else None,
                    )

                attachments.append({"media_fbid": photo_id})

            carousel_state["in_flight"] = {"phase": "feed_publish"}
            self._save_facebook_carousel_state(post_platform, carousel_state)
            try:
                result = api.post(
                    f"/{account.platform_account_id}/feed",
                    access_token=token,
                    data={
                        "message": caption,
                        "attached_media": json.dumps(attachments),
                    },
                )
            except Exception as exc:
                code, subcode, fbtrace_id = self._facebook_carousel_error_diagnostics(exc)
                logger.warning(
                    "FACEBOOK_CAROUSEL_FEED target_id=%s stage=feed_publish_failed "
                    "error_type=%s error_code=%s error_subcode=%s fbtrace_id=%s",
                    getattr(post_platform, "id", None),
                    type(exc).__name__,
                    code,
                    subcode,
                    fbtrace_id,
                )
                if self._facebook_carousel_error_is_definitive(exc):
                    carousel_state["in_flight"] = None
                    self._save_facebook_carousel_state(post_platform, carousel_state)
                    raise
                raise self._ambiguous_facebook_carousel_error(
                    "Facebook carousel publication outcome could not be confirmed; "
                    "reconcile before retrying."
                ) from exc

            feed_post_id = (
                result.get("post_id") or result.get("id")
                if isinstance(result, dict)
                else None
            )
            if not feed_post_id:
                raise self._ambiguous_facebook_carousel_error(
                    "Facebook did not return a carousel post ID; reconcile before retrying."
                )
            carousel_state["feed_post_id"] = str(feed_post_id)
            carousel_state["in_flight"] = None
            self._save_facebook_carousel_state(post_platform, carousel_state)
        else:
            raise PublishingValidationError("Facebook mixed-media publishing is not supported.")
        external_id = result.get("post_id") or result.get("id") or reel_video_id
        if not external_id:
            raise ProviderPublishingError("Facebook did not return a publication ID.")
        return {"external_post_id": str(external_id)}

    def publish_instagram(self, *, post_platform):
        """Publish or resume one Instagram target without duplicating containers."""
        try:
            return self._publish_instagram(post_platform=post_platform)
        except InstagramAPIError as exc:
            self._retry_transient_instagram_error(exc)

    @staticmethod
    def _retry_transient_instagram_error(exc):
        """Route only known transient Instagram API limits through retry."""
        error = getattr(exc, "error_payload", {}).get("error", {})
        message = str(error.get("message") or exc).lower()
        error_subcode = str(error.get("error_subcode") or "")
        clearly_rate_limited = (
            getattr(exc, "status_code", None) == 429
            or "rate limit" in message
            or "rate limited" in message
            or "request limit" in message
            or "too many requests" in message
        )
        if (
            str(error.get("code")) == "4"
            and error_subcode != "2207051"
            and clearly_rate_limited
        ):
            raise MediaProcessingPending(
                "Instagram API rate limit reached; publishing will resume.",
                rate_limited=True,
            ) from exc
        raise exc

    @staticmethod
    def _is_instagram_media_publish_restriction(exc):
        """Return whether Meta rejected this publication as an app restriction."""
        error = getattr(exc, "error_payload", {}).get("error", {})
        return (
            str(error.get("code")) == "4"
            and str(error.get("error_subcode")) == "2207051"
        )

    @classmethod
    def _ambiguous_instagram_media_publish_error(cls, exc):
        """Surface an unresolved provider outcome without retrying the container."""
        diagnostics = cls._instagram_diagnostic_fields(
            getattr(exc, "error_payload", None),
        )
        fields = (
            ("provider_message", diagnostics["message"]),
            ("provider_code", diagnostics["code"]),
            ("error_subcode", diagnostics["error_subcode"]),
            ("http_status", getattr(exc, "status_code", None)),
            ("fbtrace_id", diagnostics["fbtrace_id"]),
        )
        details = [
            f"{name}={value}"
            for name, value in fields
            if value not in (None, "")
        ]
        outcome = ProviderPublishingError(" ".join([
            "Instagram publish outcome could not be confirmed. The existing "
            "provider container was preserved; manual reconciliation may be "
            "required.",
            *details,
        ]))
        outcome.ambiguous_media_publish = True
        return outcome

    def _publish_instagram(self, *, post_platform):
        account = post_platform.social_account
        credential = get_active_instagram_credential(social_account=account)
        if not credential:
            raise PublishingValidationError("Instagram credential is not active.")
        token = decrypt_instagram_token(credential.encrypted_access_token)
        api = InstagramAPIClient()
        media = self._media(post_platform)
        content_type = (post_platform.content_type or "POST").upper()

        if len(media) > 1:
            if content_type not in {"POST", "CAROUSEL"}:
                raise PublishingValidationError(
                    "Instagram Stories and Reels require exactly one media file."
                )

            child_ids = post_platform.provider_state.get("carousel_children", [])
            if len(child_ids) < len(media):
                for child_index, item in enumerate(
                    media[len(child_ids) :],
                    start=len(child_ids),
                ):
                    source = "image_url" if item.media_type == "IMAGE" else "video_url"
                    try:
                        child_payload = {
                            source: self._instagram_media_url(item),
                            "is_carousel_item": "true",
                        }
                        if item.media_type == "VIDEO":
                            child_payload["media_type"] = "VIDEO"
                        logger.info(
                            "INSTAGRAM_CAROUSEL_CHILD_CREATE_START target_id=%s "
                            "child_index=%s media_type=%s stage=child_create "
                            "http_status=%s error_code=%s error_subcode=%s fbtrace_id=%s",
                            getattr(post_platform, "id", None),
                            child_index,
                            item.media_type,
                            None,
                            None,
                            None,
                            None,
                        )
                        child = api.graph_post(
                            f"{account.platform_account_id}/media",
                            access_token=token,
                            data=child_payload,
                        )
                        logger.info(
                            "INSTAGRAM_CAROUSEL_CHILD_CREATE_SUCCESS target_id=%s "
                            "child_index=%s media_type=%s stage=child_create "
                            "http_status=%s error_code=%s error_subcode=%s fbtrace_id=%s",
                            getattr(post_platform, "id", None),
                            child_index,
                            item.media_type,
                            getattr(api, "last_response_status_code", None),
                            None,
                            None,
                            None,
                        )
                    except InstagramAPIError as exc:
                        diagnostics = self._instagram_diagnostic_fields(
                            getattr(exc, "error_payload", None),
                        )
                        logger.warning(
                            "INSTAGRAM_CAROUSEL_CHILD_CREATE_FAILURE target_id=%s "
                            "child_index=%s media_type=%s stage=child_create "
                            "http_status=%s error_code=%s error_subcode=%s fbtrace_id=%s",
                            getattr(post_platform, "id", None),
                            child_index,
                            item.media_type,
                            getattr(exc, "status_code", None),
                            diagnostics["code"],
                            diagnostics["error_subcode"],
                            diagnostics["fbtrace_id"],
                        )
                        if item.media_type == "IMAGE":
                            self._retry_unavailable_instagram_image(exc)
                        raise
                    if not child.get("id"):
                        raise ProviderPublishingError(
                            "Instagram did not return a child container ID."
                        )
                    child_ids.append(str(child["id"]))
                    post_platform.provider_state = {
                        **post_platform.provider_state,
                        "carousel_children": child_ids,
                    }
                    post_platform.save(update_fields=["provider_state", "updated_at"])
                raise MediaProcessingPending("Instagram carousel media is still processing.")

            for child_id in child_ids:
                state = api.graph_get(
                    child_id,
                    access_token=token,
                    params={"fields": "status_code"},
                )
                if state.get("status_code") not in {"FINISHED", "PUBLISHED"}:
                    raise MediaProcessingPending(
                        "Instagram carousel media is still processing."
                    )

            if not post_platform.provider_container_id:
                container = api.graph_post(
                    f"{account.platform_account_id}/media",
                    access_token=token,
                    data={
                        "media_type": "CAROUSEL",
                        "children": ",".join(child_ids),
                        "caption": post_platform.post.caption,
                    },
                )
                container_id = container.get("id")
                if not container_id:
                    raise ProviderPublishingError(
                        "Instagram did not return a carousel container ID."
                    )
                post_platform.provider_container_id = str(container_id)
                post_platform.save(
                    update_fields=["provider_container_id", "updated_at"]
                )
                raise MediaProcessingPending("Instagram carousel is still processing.")
        else:
            item = media[0]
            if content_type == "REEL" and item.media_type != "VIDEO":
                raise PublishingValidationError("Instagram Reels require exactly one video.")
            if content_type not in {"POST", "REEL", "STORY"}:
                raise PublishingValidationError("Unsupported Instagram content type.")

            if post_platform.provider_container_id:
                return self._publish_instagram_container(
                    api=api,
                    token=token,
                    account_id=account.platform_account_id,
                    post_platform=post_platform,
                )

            source = "image_url" if media[0].media_type == "IMAGE" else "video_url"
            payload = {
                source: self._instagram_media_url(item),
                "caption": post_platform.post.caption,
            }

            # Instagram image posts use the image_url container contract.
            # Supplying media_type=IMAGE makes this endpoint reject the
            # request as unsupported. Only non-image media requires an
            # explicit media type.
            if content_type == "REEL":
                payload["media_type"] = "REELS"
            elif content_type == "STORY":
                payload["media_type"] = "STORIES"
            elif media[0].media_type == "VIDEO":
                payload["media_type"] = "REELS"

            try:
                container = api.graph_post(
                    f"{account.platform_account_id}/media",
                    access_token=token,
                    data=payload,
                )
            except InstagramAPIError as exc:
                if item.media_type == "IMAGE":
                    self._retry_unavailable_instagram_image(exc)
                raise
            container_id = container.get("id")
            if not container_id:
                raise ProviderPublishingError("Instagram did not return a media container ID.")
            post_platform.provider_container_id = str(container_id)
            post_platform.save(update_fields=["provider_container_id", "updated_at"])

            # Preserve the established single-image feed flow. Images are
            # immediately eligible for the status check; video-derived
            # containers continue through the retry/resume path below.
            if content_type == "POST" and item.media_type == "IMAGE":
                return self._publish_instagram_container(
                    api=api,
                    token=token,
                    account_id=account.platform_account_id,
                    post_platform=post_platform,
                )

            raise MediaProcessingPending("Instagram media is still processing.")

        return self._publish_instagram_container(
            api=api,
            token=token,
            account_id=account.platform_account_id,
            post_platform=post_platform,
        )

    @staticmethod
    def _publish_instagram_container(*, api, token, account_id, post_platform):
        container_id = post_platform.provider_container_id
        state = api.graph_get(
            container_id,
            access_token=token,
            params={"fields": "status_code,status"},
        )
        MetaPublisher._log_instagram_container_status(
            post_platform=post_platform,
            api=api,
            state=state,
        )
        status_code = state.get("status_code")
        if status_code == "IN_PROGRESS":
            raise MediaProcessingPending("Instagram media is still processing.")
        if status_code == "PUBLISHED":
            # The exact stored container is already terminal at Meta. Do not
            # replay media_publish: Meta did not provide a Media ID here, so
            # retain an empty external ID rather than inventing one.
            return {
                "external_post_id": "",
                "provider_container_id": str(container_id),
            }
        if status_code == "ERROR":
            status_detail = str(state.get("status") or "").strip()
            if status_detail:
                raise ProviderPublishingError(
                    f"Instagram media container is error: {status_detail}"
                )
            raise ProviderPublishingError("Instagram media container is error.")
        if status_code == "EXPIRED":
            raise ProviderPublishingError(
                f"Instagram media container is {status_code.lower()}."
            )
        if status_code != "FINISHED":
            raise ProviderPublishingError(
                f"Instagram media container returned an unknown status: {status_code!r}."
            )
        try:
            result = api.graph_post(
                f"{account_id}/media_publish",
                access_token=token,
                data={"creation_id": str(container_id)},
            )
        except InstagramAPIError as exc:
            MetaPublisher._log_instagram_media_publish_failure(
                post_platform=post_platform,
                exc=exc,
            )
            if MetaPublisher._is_instagram_media_publish_restriction(exc):
                raise MetaPublisher._ambiguous_instagram_media_publish_error(exc) from exc
            raise
        if not result.get("id"):
            raise ProviderPublishingError("Instagram did not return a publication ID.")
        logger.info(
            "Instagram media_publish succeeded target_id=%s container_id=%s http_status=%s media_id=%s",
            getattr(post_platform, "id", None),
            container_id,
            getattr(api, "last_response_status_code", None),
            result.get("id"),
        )
        return {"external_post_id": str(result["id"]), "provider_container_id": str(container_id)}
