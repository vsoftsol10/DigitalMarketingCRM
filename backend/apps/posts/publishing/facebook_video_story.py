"""Durable, conservative recovery for Facebook Page video Stories only."""

import hashlib
import logging
import random
import re
import uuid
from contextlib import contextmanager
from datetime import timedelta
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.common.media_storage.base import ObjectMetadata
from apps.common.media_storage.exceptions import MediaStorageError
from apps.common.media_storage.r2 import R2MediaStorage
from apps.integrations.meta.exceptions import MetaAPIError, MetaStoryTransferError
from ..media_access import PostMediaAccess
from ..models import PostMediaStorageProvider, PostPlatform
from .exceptions import ProviderPublishingError

STATE_KEY = "facebook_video_story"
logger = logging.getLogger(__name__)
LEASE = timedelta(minutes=35)
RECOVERY_WINDOW = timedelta(hours=2)
MAX_CHECKS = 8
MAX_TRANSFERS = 4
INTENTS = {"START_INTENT", "UPLOAD_INTENT", "FINISH_INTENT"}
_STATUS_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_STATUS_SECRET_RE = re.compile(
    r'''(?i)(["']?(?:access[_-]?token|oauth[_-]?token|authorization|token|secret|signature)["']?\s*[:=]\s*["']?)[^"'\s,;&}]+'''
)
_STATUS_AUTH_RE = re.compile(r"(?i)\b(?:OAuth|Bearer)\s+[^\s,;]+")


class FacebookStoryPending(Exception):
    """A durable recovery check is scheduled; continue other targets."""


class FacebookStoryUnresolved(ProviderPublishingError):
    ambiguous_media_publish = True


def _keys():
    active = getattr(settings, "META_CREDENTIAL_ENCRYPTION_KEY", "")
    previous = getattr(settings, "META_STORY_PREVIOUS_ENCRYPTION_KEYS", [])
    if not active:
        raise ValueError("Story upload encryption is not configured.")
    return [Fernet(key.encode()) for key in [active, *previous]]


def _valid_url(url):
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https" and parsed.hostname == "rupload.facebook.com"
            and parsed.port in (None, 443) and not parsed.username and not parsed.password
        )
    except (TypeError, ValueError):
        return False


def _encrypt_url(url):
    if not _valid_url(url):
        raise ValueError("Invalid Story upload destination.")
    return _keys()[0].encrypt(url.encode()).decode()


def _decrypt_url(value):
    for key in _keys():
        try:
            url = key.decrypt(value.encode()).decode()
            if _valid_url(url):
                return url
        except (InvalidToken, UnicodeError, AttributeError):
            continue
    raise ValueError("Story upload destination cannot be decrypted.")


def _identity(media):
    key = media.r2_object_key if media.storage_provider == PostMediaStorageProvider.R2 else media.file.name
    return hashlib.sha256(str(key).encode()).hexdigest()


def _size(media):
    return media.file_size or PostMediaAccess(media).size


def _verified_etag(media):
    if media.storage_provider != PostMediaStorageProvider.R2 or not media.r2_upload_session_id:
        return None
    etag = (media.r2_upload_session.metadata or {}).get("verified_r2_etag")
    return etag if isinstance(etag, str) and etag.strip() and not etag.startswith("W/") else None


def _state(target):
    return dict((target.provider_state or {}).get(STATE_KEY) or {})


def _store(target, state):
    values = dict(target.provider_state or {})
    values[STATE_KEY] = state
    target.provider_state = values
    target.save(update_fields=["provider_state", "updated_at"])
    logger.info("facebook_video_story target_id=%s phase=%s checks=%s transfers=%s",
                target.pk, state.get("phase"), state.get("checks"), state.get("transfers"))


def _unresolved_state(state, reason):
    state.update(phase="UNRESOLVED", reason=reason, owner=None, next_attempt_at=None)


def _claim(target_id, media):
    now = timezone.now()
    owner = str(uuid.uuid4())
    problem = None
    with transaction.atomic():
        target = PostPlatform.objects.select_for_update().get(pk=target_id)
        state = _state(target)
        if state and state.get("phase") == "PUBLISHED":
            return state, None
        if state and state.get("phase") == "UNRESOLVED":
            problem = "Facebook Story outcome requires reconciliation."
        elif state and state.get("owner"):
            expires = parse_datetime(state.get("lease_until") or "")
            if expires and expires > now:
                raise FacebookStoryPending()
            if state.get("phase") == "FINISH_INTENT" and state.get("video_id"):
                # A prior FINISH may still complete. Only read-only reconciliation
                # is allowed after taking over this state.
                state["phase"] = "CHECK_FINISH"
            elif state.get("phase") == "UPLOAD_INTENT" and state.get("video_id"):
                # The recovery lease exceeds the configured Celery hard limit.
                # Reconcile Meta's offset before any further binary request.
                state["phase"] = "CHECK_UPLOAD"
            elif state.get("phase") in INTENTS:
                _unresolved_state(state, "expired_external_operation")
                _store(target, state)
                problem = "Facebook Story operation may still be in progress."
        elif state and state.get("next_attempt_at"):
            due = parse_datetime(state["next_attempt_at"])
            if due and due > now:
                raise FacebookStoryPending()
        if not problem:
            if not state:
                state = {
                    "version": 1, "phase": "NEW", "media_id": str(media.pk),
                    "source_identity": _identity(media), "source_size": _size(media),
                    "verified_etag": _verified_etag(media), "checks": 0, "transfers": 0,
                    "deadline": (now + RECOVERY_WINDOW).isoformat(),
                }
            if (
                state.get("version") != 1 or state.get("media_id") != str(media.pk)
                or state.get("source_identity") != _identity(media)
                or state.get("source_size") != _size(media)
                or not isinstance(_size(media), int) or _size(media) <= 0
                or state.get("verified_etag") != _verified_etag(media)
            ):
                _unresolved_state(state, "source_changed")
                _store(target, state)
                problem = "Facebook Story source identity changed."
            else:
                state.update(owner=owner, lease_until=(now + LEASE).isoformat(),
                             next_attempt_at=(now + LEASE).isoformat())
                _store(target, state)
    if problem:
        raise FacebookStoryUnresolved(problem)
    return state, owner


def _save(target_id, lease_owner, state, **changes):
    with transaction.atomic():
        target = PostPlatform.objects.select_for_update().get(pk=target_id)
        current = _state(target)
        if current.get("owner") != lease_owner or current.get("phase") == "UNRESOLVED":
            raise FacebookStoryPending()
        now = timezone.now()
        lease = parse_datetime(current.get("lease_until") or "")
        if not lease or lease <= now:
            raise FacebookStoryPending()
        state.update(changes)
        state["lease_until"] = (now + LEASE).isoformat()
        state["next_attempt_at"] = state["lease_until"]
        _store(target, state)


def _stop(target_id, owner, state, reason):
    _save(target_id, owner, state)
    with transaction.atomic():
        target = PostPlatform.objects.select_for_update().get(pk=target_id)
        current = _state(target)
        if current.get("owner") == owner:
            _unresolved_state(current, reason)
            _store(target, current)
    raise FacebookStoryUnresolved("Facebook Story outcome requires reconciliation.") from None


def _defer(target_id, owner, state, reason, *, status_response=None, status_http_status=None):
    checks = int(state.get("checks", 0)) + 1
    deadline = parse_datetime(state.get("deadline") or "")
    if checks > MAX_CHECKS or not deadline or timezone.now() >= deadline:
        _stop(target_id, owner, state, "recovery_budget_exhausted")
    delay = min(15 * 2 ** (checks - 1), 300) + random.uniform(0, 10)
    _save(target_id, owner, state, checks=checks, reason=reason,
          owner=None, next_attempt_at=(timezone.now() + timedelta(seconds=delay)).isoformat())
    if status_response is not None:
        _log_status_decision(
            target_id,
            state,
            decision="deferred_check",
            recovery_task_scheduled=True,
            http_status=status_http_status,
        )
    raise FacebookStoryPending() from None


def _status_error(payload):
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error")
    if isinstance(error, dict):
        return error
    status = payload.get("status")
    if not isinstance(status, dict):
        return {}
    errors = status.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0]
    for phase_name in ("uploading_phase", "processing_phase", "publishing_phase"):
        phase = status.get(phase_name)
        errors = phase.get("errors") if isinstance(phase, dict) else None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            return errors[0]
    return {}


def _safe_status_scalar(value, *, limit=80):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return _safe_status_message(value)[:limit]
    return None


def _safe_status_message(value):
    if not isinstance(value, str):
        return None
    message = _STATUS_URL_RE.sub("[redacted-url]", value)
    message = _STATUS_AUTH_RE.sub("[redacted-authorization]", message)
    message = _STATUS_SECRET_RE.sub(r"\1[redacted]", message)
    return message[:300]


def _log_status_response(target_id, state, api, payload, http_status=None):
    status = payload.get("status") if isinstance(payload, dict) else None
    status = status if isinstance(status, dict) else {}
    upload = status.get("uploading_phase")
    upload = upload if isinstance(upload, dict) else {}
    processing = status.get("processing_phase")
    processing = processing if isinstance(processing, dict) else {}
    publishing = status.get("publishing_phase")
    publishing = publishing if isinstance(publishing, dict) else {}
    error = _status_error(payload)
    logger.info(
        "facebook_video_story_status target_id=%s http_status=%s "
        "upload_status=%s bytes_transfered=%s total_bytes=%s "
        "processing_status=%s publishing_status=%s video_status=%s "
        "meta_error_code=%s meta_error_subcode=%s meta_error_message=%s "
        "phase=%s checks=%s transfers=%s",
        target_id,
        http_status if http_status is not None else getattr(api, "last_response_status_code", None),
        _safe_status_scalar(upload.get("status")),
        _safe_status_scalar(upload.get("bytes_transfered")),
        _safe_status_scalar(upload.get("total_bytes")),
        _safe_status_scalar(processing.get("status")),
        _safe_status_scalar(publishing.get("status")),
        _safe_status_scalar(status.get("video_status")),
        _safe_status_scalar(error.get("code")),
        _safe_status_scalar(error.get("error_subcode", error.get("subcode"))),
        _safe_status_message(error.get("message")),
        state.get("phase"), state.get("checks", 0), state.get("transfers", 0),
    )


def _log_status_decision(
    target_id, state, *, decision, recovery_task_scheduled, http_status=None,
    next_attempt_at=None,
):
    logger.info(
        "facebook_video_story_status_decision target_id=%s decision=%s "
        "phase=%s checks=%s transfers=%s next_attempt_at=%s "
        "http_status=%s recovery_task_scheduled=%s recovery_task_dispatched=false",
        target_id, decision, state.get("phase"), state.get("checks", 0),
        state.get("transfers", 0),
        state.get("next_attempt_at") if next_attempt_at is None and recovery_task_scheduled else next_attempt_at,
        http_status, recovery_task_scheduled,
    )


def parse_upload_status(payload, size):
    """Return (upload status, authoritative offset, publication status)."""
    status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(status, dict):
        raise ValueError("Missing video status.")
    upload = status.get("uploading_phase") or {}
    publication = status.get("publishing_phase") or {}
    if not isinstance(upload, dict) or not isinstance(publication, dict):
        raise ValueError("Invalid video status.")
    offset = upload.get("bytes_transfered")
    if offset is not None:
        if isinstance(offset, bool) or not (
            isinstance(offset, int) or isinstance(offset, str) and offset.isascii() and offset.isdigit()
        ):
            raise ValueError("Invalid upload offset.")
        offset = int(offset)
        if not 0 <= offset <= size:
            raise ValueError("Invalid upload offset.")
    return upload.get("status"), offset, publication.get("publish_status"), status.get("video_status")


@contextmanager
def _source(media, state, offset):
    etag = state.get("verified_etag")
    if media.storage_provider == PostMediaStorageProvider.R2:
        if offset and not etag:
            raise MediaStorageError("Verified source identity is required to resume.")
        with R2MediaStorage().open_file(
            media.r2_object_key, expected_etag=etag, offset=offset,
            expected_size=state["source_size"],
        ) as reader:
            if reader.size != state["source_size"] - offset:
                raise MediaStorageError("R2 source length changed.")
            yield reader.stream
    else:
        if offset:
            raise MediaStorageError("Verified source identity is required to resume.")
        access = PostMediaAccess(media)
        try:
            yield access.open("rb")
        finally:
            access.close()


def _find_story(api, token, page_id, video_id):
    after = None
    for _ in range(5):
        result = api.get(f"/{page_id}/stories", access_token=token,
                         params={"after": after} if after else None)
        for item in result.get("data", []):
            if str(item.get("media_id")) == str(video_id) and item.get("status") == "PUBLISHED":
                return str(item.get("post_id") or "")
        paging = result.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
    return ""


def publish_facebook_video_story(*, api, token, page_id, target, media):
    state, owner = _claim(target.pk, media)
    if owner is None:
        return {"external_post_id": state["published_post_id"]}
    target_id = target.pk
    # The active encryption key must be usable before creating a Meta session.
    try:
        _keys()
    except (ValueError, TypeError):
        _stop(target_id, owner, state, "encryption_unavailable")

    if state.get("verified_etag") and state["phase"] in {"NEW", "START_INTENT", "SESSION_READY"}:
        try:
            current = R2MediaStorage().get_metadata(media.r2_object_key)
        except Exception:
            _stop(target_id, owner, state, "source_identity_unavailable")
        if current.etag != state["verified_etag"] or current.size != state["source_size"]:
            _stop(target_id, owner, state, "source_identity_changed")

    if state["phase"] == "NEW":
        _save(target_id, owner, state, phase="START_INTENT")
        try:
            started = api.post(f"/{page_id}/video_stories", access_token=token,
                               data={"upload_phase": "START"})
        except Exception as exc:
            if isinstance(exc, MetaAPIError) and exc.status_code and 400 <= exc.status_code < 500 and exc.error_payload:
                _save(target_id, owner, state, phase="FAILED", owner=None, next_attempt_at=None)
                raise ProviderPublishingError("Facebook Story session was rejected.") from None
            _stop(target_id, owner, state, "start_outcome_unknown")
        video_id = started.get("video_id") if isinstance(started, dict) else None
        upload_url = started.get("upload_url") if isinstance(started, dict) else None
        if not video_id or not _valid_url(upload_url):
            _stop(target_id, owner, state, "start_response_invalid")
        try:
            encrypted = _encrypt_url(upload_url)
        except (ValueError, TypeError):
            _stop(target_id, owner, state, "upload_url_encryption_failed")
        _save(target_id, owner, state, phase="SESSION_READY", video_id=str(video_id),
              encrypted_upload_url=encrypted)

    if state["phase"] == "FAILED":
        _stop(target_id, owner, state, "start_rejected")

    if state["phase"] == "CHECK_FINISH":
        try:
            story_id = _find_story(api, token, page_id, state["video_id"])
        except Exception:
            story_id = ""
        if story_id:
            _save(target_id, owner, state, phase="PUBLISHED", published_post_id=story_id,
                  owner=None, next_attempt_at=timezone.now().isoformat(), encrypted_upload_url=None)
            return {"external_post_id": story_id}
        _defer(target_id, owner, state, "finish_unconfirmed")

    offset = 0
    if state["phase"] == "CHECK_UPLOAD":
        try:
            response = api.get(f"/{state['video_id']}", access_token=token, params={"fields": "status"})
        except MetaAPIError as exc:
            response = exc.error_payload if isinstance(exc.error_payload, dict) else {}
            _log_status_response(target_id, state, api, response, exc.status_code)
            _defer(
                target_id, owner, state, "status_unavailable",
                status_response=response, status_http_status=exc.status_code,
            )
        except Exception:
            _defer(target_id, owner, state, "status_unavailable")
        _log_status_response(target_id, state, api, response)
        try:
            upload_status, offset, published, video_status = parse_upload_status(response, state["source_size"])
        except ValueError:
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            _stop(target_id, owner, state, "invalid_status")
        if published == "published":
            _save(target_id, owner, state, phase="CHECK_FINISH")
            _defer(
                target_id, owner, state, "publication_reconciliation",
                status_response=response,
                status_http_status=getattr(api, "last_response_status_code", None),
            )
        if video_status in {"expired", "upload_failed"}:
            _save(target_id, owner, state, phase="FAILED", owner=None,
                  next_attempt_at=timezone.now().isoformat(), encrypted_upload_url=None)
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            raise ProviderPublishingError("Facebook Story upload session expired.")
        if upload_status in {"complete", "completed"}:
            if offset is not None and offset != state["source_size"]:
                _log_status_decision(
                    target_id, state, decision="failure", recovery_task_scheduled=False,
                    http_status=getattr(api, "last_response_status_code", None),
                )
                _stop(target_id, owner, state, "inconsistent_status")
            _save(target_id, owner, state, phase="UPLOAD_COMPLETE")
            _log_status_decision(
                target_id, state, decision="finish", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
        elif upload_status == "error":
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            _stop(target_id, owner, state, "upload_status_error")
        elif state.get("upload_ack") or offset == state["source_size"]:
            _defer(
                target_id, owner, state, "upload_processing",
                status_response=response,
                status_http_status=getattr(api, "last_response_status_code", None),
            )
        elif upload_status == "error" or offset is None:
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            _stop(target_id, owner, state, "upload_status_unusable")
        elif upload_status not in {"in_progress", "not_started"}:
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            _stop(target_id, owner, state, "upload_status_unusable")
        elif not state.get("verified_etag") or state.get("transfer_reason") in {
            "certificate_verification_failed", "upload_rejected",
        }:
            _log_status_decision(
                target_id, state, decision="failure", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )
            _stop(target_id, owner, state, "automatic_resume_unavailable")
        else:
            _save(target_id, owner, state, confirmed_offset=offset)
            _log_status_decision(
                target_id, state, decision="resume_upload", recovery_task_scheduled=False,
                http_status=getattr(api, "last_response_status_code", None),
            )

    if state["phase"] in {"SESSION_READY", "CHECK_UPLOAD"}:
        if state.get("transfers", 0) >= MAX_TRANSFERS:
            _stop(target_id, owner, state, "transfer_budget_exhausted")
        try:
            upload_url = _decrypt_url(state["encrypted_upload_url"])
        except (ValueError, TypeError, KeyError):
            _stop(target_id, owner, state, "upload_url_unavailable")
        # Rotate the stored ciphertext to the active key on successful decryption.
        _save(target_id, owner, state, encrypted_upload_url=_encrypt_url(upload_url))
        try:
            with _source(media, state, offset) as stream:
                _save(target_id, owner, state, phase="UPLOAD_INTENT", transfers=state.get("transfers", 0) + 1)
                try:
                    response = api.upload_story_video(
                        upload_url, access_token=token, video_file=stream,
                        file_size=state["source_size"], offset=offset,
                    )
                except MetaStoryTransferError as exc:
                    _save(target_id, owner, state, phase="CHECK_UPLOAD", upload_ack=False,
                          transfer_reason=exc.reason)
                    _defer(target_id, owner, state, "transfer_interrupted")
                except MetaAPIError as exc:
                    rejected = isinstance(exc.status_code, int) and 400 <= exc.status_code < 500
                    _save(target_id, owner, state, phase="CHECK_UPLOAD", upload_ack=False,
                          transfer_reason="upload_rejected" if rejected else "upload_response_error")
                    _defer(target_id, owner, state, "transfer_unconfirmed")
                except Exception:
                    _save(target_id, owner, state, phase="CHECK_UPLOAD", upload_ack=False,
                          transfer_reason="upload_response_error")
                    _defer(target_id, owner, state, "transfer_unconfirmed")
                upload_ack = (
                    isinstance(response, dict) and response.get("success") is True
                )
                if upload_ack:
                    # Meta's explicit binary-upload acknowledgement is the
                    # completion boundary for this request. Persist it before
                    # FINISH so a worker crash resumes from UPLOAD_COMPLETE
                    # instead of retransferring bytes or requiring a status
                    # poll that can lag behind the acknowledged upload.
                    _save(
                        target_id,
                        owner,
                        state,
                        phase="UPLOAD_COMPLETE",
                        upload_ack=True,
                    )
                else:
                    _save(
                        target_id,
                        owner,
                        state,
                        phase="CHECK_UPLOAD",
                        upload_ack=False,
                    )
                    _defer(target_id, owner, state, "upload_ack_missing")
        except MediaStorageError:
            _stop(target_id, owner, state, "source_unavailable_or_changed")

    if state["phase"] == "UPLOAD_COMPLETE":
        _save(target_id, owner, state, phase="FINISH_INTENT")
        try:
            result = api.post(f"/{page_id}/video_stories", access_token=token,
                              data={"upload_phase": "FINISH", "video_id": state["video_id"],
                                    "video_state": "PUBLISHED"})
        except Exception:
            _save(target_id, owner, state, phase="CHECK_FINISH")
            _defer(target_id, owner, state, "finish_unconfirmed")
        story_id = (result.get("post_id") or result.get("id")) if isinstance(result, dict) else None
        if not story_id or result.get("success") is False:
            _save(target_id, owner, state, phase="CHECK_FINISH")
            _defer(target_id, owner, state, "finish_unconfirmed")
        _save(target_id, owner, state, phase="PUBLISHED", published_post_id=str(story_id),
              owner=None, next_attempt_at=timezone.now().isoformat(), encrypted_upload_url=None)
        return {"external_post_id": str(story_id)}
    _stop(target_id, owner, state, "unexpected_phase")
