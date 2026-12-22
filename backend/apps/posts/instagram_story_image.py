"""Prepare and stage public, temporary Instagram Story images.

Configure an R2 lifecycle expiration for instagram-story-derivatives/ to
remove objects left by worker crashes or unresolved provider requests.
"""

import io
import logging
import random
import re
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import requests
from django.conf import settings
from PIL import Image, ImageCms, ImageOps

from apps.common.media_storage.r2 import R2MediaStorage
from apps.integrations.instagram.exceptions import InstagramAPIError
from .media_access import PostMediaAccess
from .publishing.exceptions import (
    MediaProcessingPending,
    ProviderPublishingError,
    PublishingValidationError,
)

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 7_500_000
MAX_SOURCE_PIXELS = 60_000_000
MAX_OUTPUT_EDGE = 2560
MAX_ICC_BYTES = 1_048_576
CHUNK_BYTES = 1024 * 1024
PUBLIC_CHECK_ATTEMPTS = 3


@dataclass(frozen=True)
class StoryImageDerivative:
    path: Path
    size: int
    content_type: str = "image/jpeg"


def _copy_source(media, destination):
    access = PostMediaAccess(media)
    expected = access.size
    limit = settings.MEDIA_UPLOAD_MAX_IMAGE_BYTES
    if expected is not None and expected > limit:
        raise PublishingValidationError("Instagram Story image exceeds the source size limit.")
    total = 0
    try:
        stream = access.open("rb")
        with destination.open("wb") as output:
            while True:
                chunk = stream.read(CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if len(chunk) > CHUNK_BYTES or total > limit:
                    raise PublishingValidationError("Instagram Story image exceeds the source size limit.")
                output.write(chunk)
    finally:
        access.close()
    if not total or (expected is not None and total != expected):
        raise PublishingValidationError("Instagram Story image size could not be verified.")
    return total


def _to_srgb(image, icc):
    if icc:
        if len(icc) > MAX_ICC_BYTES:
            raise PublishingValidationError("Instagram Story image color profile is too large.")
        try:
            source_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            color = image if image.mode in {"RGB", "CMYK", "L"} else image.convert("RGB")
            try:
                return ImageCms.profileToProfile(
                    color, source_profile, ImageCms.createProfile("sRGB"), outputMode="RGB"
                )
            finally:
                if color is not image:
                    color.close()
        except (OSError, ValueError, ImageCms.PyCMSError) as exc:
            raise PublishingValidationError("Instagram Story image color profile is invalid.") from exc
    if image.mode == "CMYK":
        raise PublishingValidationError("Convert the CMYK Story image to sRGB before publishing.")
    return image.convert("RGB")


@contextmanager
def prepare_instagram_story_image(media):
    """Yield None for a verified original JPEG, otherwise a temporary JPEG."""
    with TemporaryDirectory(prefix="dmcrm-ig-story-") as directory:
        source = Path(directory) / "source"
        output = Path(directory) / "story.jpg"
        try:
            size = _copy_source(media, source)
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(source) as probe:
                    if probe.format not in {"JPEG", "PNG"} or getattr(probe, "n_frames", 1) != 1:
                        raise PublishingValidationError("Instagram Stories require a static JPEG or PNG.")
                    if probe.width * probe.height > MAX_SOURCE_PIXELS:
                        raise PublishingValidationError(
                            "Instagram Story image exceeds the 60 megapixel processing limit. Resize it first."
                        )
                    probe.verify()
                with Image.open(source) as image:
                    icc = image.info.get("icc_profile")
                    exif = image.getexif()
                    orientation = exif.get(274, 1)
                    color_space = exif.get_ifd(34665).get(40961) if 34665 in exif else None
                    if not icc and color_space not in (None, 1, 65535):
                        raise PublishingValidationError(
                            "Convert the Instagram Story image to sRGB before publishing."
                        )
                    declared = str(getattr(media, "mime_type", "") or "").lower()
                    if declared and declared != {"JPEG": "image/jpeg", "PNG": "image/png"}[image.format]:
                        raise PublishingValidationError("Instagram Story image format does not match its MIME type.")
                    compliant = (
                        image.format == "JPEG" and image.mode == "RGB"
                        and size <= MAX_OUTPUT_BYTES and max(image.size) <= MAX_OUTPUT_EDGE
                        and orientation == 1 and not icc
                    )
                    if compliant:
                        image.load()
                    else:
                        # JPEG draft decoding reduces memory for large sources.
                        # PNG decoding remains bounded by MAX_SOURCE_PIXELS.
                        if image.format == "JPEG":
                            image.draft(image.mode, (MAX_OUTPUT_EDGE, MAX_OUTPUT_EDGE))
                        image.thumbnail((MAX_OUTPUT_EDGE, MAX_OUTPUT_EDGE), Image.Resampling.LANCZOS)
                        oriented = ImageOps.exif_transpose(image)
                        try:
                            if "A" in oriented.getbands() or "transparency" in oriented.info:
                                rgba = oriented.convert("RGBA")
                                try:
                                    background = Image.new("RGB", rgba.size, "white")
                                    background.paste(rgba, mask=rgba.getchannel("A"))
                                    try:
                                        rgb = _to_srgb(background, icc)
                                    finally:
                                        background.close()
                                finally:
                                    rgba.close()
                            else:
                                rgb = _to_srgb(oriented, icc)
                            try:
                                for quality in (92, 86, 80, 74, 68, 60, 50):
                                    rgb.save(output, "JPEG", quality=quality, optimize=True, exif=b"")
                                    if output.stat().st_size <= MAX_OUTPUT_BYTES:
                                        break
                                else:
                                    raise PublishingValidationError(
                                        "Instagram Story image could not be compressed below 8 MB. Resize it first."
                                    )
                            finally:
                                rgb.close()
                        finally:
                            oriented.close()
        except PublishingValidationError:
            raise
        except Exception:
            raise PublishingValidationError(
                "Instagram Story image could not be safely decoded or prepared. Check the image and retry."
            ) from None
        yield None if compliant else StoryImageDerivative(output, output.stat().st_size)


def verify_public_story_image(url, expected_size):
    """Check the public derivative without credentials or redirects.

    Only this read-only GET is retried. It cannot create Meta containers.
    """
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise PublishingValidationError("Instagram Story derivative requires a public HTTPS URL.")
    for attempt in range(PUBLIC_CHECK_ATTEMPTS):
        retry_after = None
        try:
            with requests.get(url, stream=True, allow_redirects=False, timeout=(5, 15)) as response:
                if response.status_code in {429, 500, 502, 503, 504}:
                    retry_after = response.headers.get("Retry-After")
                elif response.status_code != 200:
                    break
                else:
                    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if content_type != "image/jpeg" or response.headers.get("Content-Length") != str(expected_size):
                        break
                    prefix = next(response.iter_content(chunk_size=16), b"")
                    if prefix.startswith(b"\xff\xd8\xff"):
                        return
                    break
        except requests.RequestException:
            pass
        if attempt + 1 < PUBLIC_CHECK_ATTEMPTS:
            delay = _safe_retry_delay(attempt, retry_after)
            if delay is None:
                break
            time.sleep(delay)
    raise PublishingValidationError(
        "Instagram Story derivative is not publicly accessible as a verified JPEG."
    ) from None


def _safe_retry_delay(attempt, retry_after):
    """Honor Retry-After without holding a worker beyond the local bound."""
    delay = 2 ** attempt + random.uniform(0, 0.5)
    if retry_after is not None:
        try:
            if str(retry_after).isdigit():
                required = int(retry_after)
            else:
                date = parsedate_to_datetime(str(retry_after))
                required = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
        delay = max(delay, required)
    return delay if delay <= 10 else None


def _save_state(target, state, *, container_id=None):
    existing = dict(target.provider_state or {})
    existing["instagram_story_image"] = state
    target.provider_state = existing
    fields = ["provider_state", "updated_at"]
    if container_id is not None:
        target.provider_container_id = container_id
        fields.append("provider_container_id")
    target.save(update_fields=fields)


def _ambiguous(phase, exc=None):
    payload = getattr(exc, "error_payload", None)
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    subcode = error.get("error_subcode") if isinstance(error, dict) else None
    if not isinstance(subcode, int) or isinstance(subcode, bool):
        subcode = None
    trace = error.get("fbtrace_id") if isinstance(error, dict) else None
    if not isinstance(trace, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", trace):
        trace = None
    logger.warning(
        "Instagram Story outcome unresolved phase=%s code=%s subcode=%s fbtrace_id=%s",
        phase, code, subcode, trace,
    )
    outcome = ProviderPublishingError(
        "Instagram publish outcome could not be confirmed. Reconcile the existing Story before retrying."
    )
    outcome.ambiguous_media_publish = True
    return outcome


def _cleanup_derivative(state, target):
    key = state.get("derivative_key")
    if not key:
        return
    # Only keys generated by this helper may be deleted.
    prefix = f"instagram-story-derivatives/{target.pk}/"
    if not isinstance(key, str) or not re.fullmatch(
        re.escape(prefix) + r"[0-9a-f]{32}\.jpg", key
    ):
        logger.warning("Instagram Story derivative cleanup skipped for invalid key")
        return
    try:
        R2MediaStorage().delete(key)
    except Exception as exc:
        logger.warning("Instagram Story derivative cleanup failed type=%s", type(exc).__name__)


def _story_container_status(api, container_id, token):
    """Retry only the read-only status request, never a Meta write."""
    for attempt in range(3):
        try:
            return api.graph_get(
                container_id, access_token=token, params={"fields": "status_code,status"}
            )
        except InstagramAPIError as exc:
            payload = exc.error_payload
            error = payload.get("error", {}) if isinstance(payload, dict) else {}
            code = error.get("code") if isinstance(error, dict) else None
            transient = code == 2 or exc.status_code in {429, 500, 502, 503, 504}
            retry_after = getattr(exc, "retry_after", None)
            if not transient or attempt == 2:
                break
            delay = _safe_retry_delay(attempt, retry_after)
            if delay is None:
                break
            time.sleep(delay)
        except Exception:
            break
    raise ProviderPublishingError("Instagram Story container status could not be verified.") from None


def publish_instagram_image_story(*, api, token, account_id, target, media, original_url):
    """Create once, then resume only the stored container. Never replay uncertain writes."""
    state = (target.provider_state or {}).get("instagram_story_image") or {}
    if not isinstance(state, dict):
        raise _ambiguous("invalid_state")
    if target.provider_container_id:
        container_id = str(target.provider_container_id)
        if not container_id.strip():
            raise _ambiguous("invalid_container")
    else:
        if state:
            raise _ambiguous("container_creation")
        with prepare_instagram_story_image(media) as derivative:
            if derivative is None:
                url = original_url()
                state = {"phase": "creating"}
                _save_state(target, state)
            else:
                key = f"instagram-story-derivatives/{target.pk}/{uuid4().hex}.jpg"
                state = {"phase": "preparing", "derivative_key": key}
                _save_state(target, state)
                try:
                    storage = R2MediaStorage()
                    with derivative.path.open("rb") as image:
                        storage.upload_file(key, image, content_type="image/jpeg")
                    url = storage.public_url(key)
                    verify_public_story_image(url, derivative.size)
                except Exception:
                    _cleanup_derivative(state, target)
                    _save_state(target, {})
                    raise PublishingValidationError(
                        "Instagram Story derivative could not be staged and verified."
                    ) from None
                state = {**state, "phase": "creating"}
                _save_state(target, state)
            try:
                response = api.graph_post(
                    f"{account_id}/media",
                    access_token=token,
                    data={"image_url": url, "media_type": "STORIES"},
                )
            except Exception as exc:
                payload = getattr(exc, "error_payload", None)
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                code = error.get("code") if isinstance(error, dict) else None
                status = getattr(exc, "status_code", None)
                definite_rejection = (
                    isinstance(exc, InstagramAPIError)
                    and isinstance(status, int) and 400 <= status < 500
                    and status not in {408, 429} and code not in {2, "2"}
                    and not (isinstance(error, dict) and error.get("is_transient"))
                )
                if definite_rejection:
                    _cleanup_derivative(state, target)
                    _save_state(target, {})
                    if code in {9004, "9004"}:
                        raise MediaProcessingPending(
                            "Instagram rejected the Story image URL."
                        ) from None
                    raise ProviderPublishingError(
                        "Instagram rejected the Story container request."
                    ) from None
                # Even code 2 does not prove the container was never created.
                # Retain the write-ahead marker and derivative for reconciliation.
                raise _ambiguous("container_creation", exc) from None
            container_id = response.get("id") if isinstance(response, dict) else None
            if not isinstance(container_id, (str, int)) or isinstance(container_id, bool) or not str(container_id).strip():
                raise _ambiguous("container_creation") from None
            container_id = str(container_id).strip()
            state = {**state, "phase": "created"}
            _save_state(target, state, container_id=container_id)
            raise MediaProcessingPending("Instagram Story is still processing.")

    status = _story_container_status(api, container_id, token)
    code = status.get("status_code") if isinstance(status, dict) else None
    if code == "PUBLISHED":
        _cleanup_derivative(state, target)
        return {"external_post_id": "", "provider_container_id": container_id}
    if state.get("phase") == "publishing":
        raise _ambiguous("media_publish")
    if code == "IN_PROGRESS":
        raise MediaProcessingPending("Instagram Story is still processing.")
    if code in {"ERROR", "EXPIRED"}:
        _cleanup_derivative(state, target)
        raise ProviderPublishingError("Instagram Story container failed or expired.")
    if code != "FINISHED":
        raise ProviderPublishingError("Instagram Story container returned an unknown status.")

    state = {**state, "phase": "publishing"}
    _save_state(target, state)
    try:
        result = api.graph_post(
            f"{account_id}/media_publish",
            access_token=token,
            data={"creation_id": container_id},
        )
    except Exception as exc:
        raise _ambiguous("media_publish", exc) from None
    publication_id = result.get("id") if isinstance(result, dict) else None
    if not isinstance(publication_id, (str, int)) or isinstance(publication_id, bool) or not str(publication_id).strip():
        raise _ambiguous("media_publish") from None
    _cleanup_derivative(state, target)
    return {"external_post_id": str(publication_id).strip(), "provider_container_id": container_id}
