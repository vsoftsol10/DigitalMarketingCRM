"""Distributed, bounded permits for per-media Meta Insights requests.

The permit is held only while a provider request is in flight. Redis server time
and expiring sorted-set entries make permits shared by Celery processes and
self-cleaning after a worker crash.
"""

import hashlib
import logging
import time
import uuid
import threading
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import caches


_GLOBAL_KEY = "insights:{meta-insights}:inflight:v1"
_ACQUIRE_TIMEOUT_SECONDS = 300
_DEFAULT_RENEW_INTERVAL_SECONDS = 10
logger = logging.getLogger(__name__)


class InsightsRequestCoordinatorError(RuntimeError):
    """The shared Redis permit service was unavailable or timed out."""


class InsightsRequestCancelled(RuntimeError):
    """A request was stopped before provider submission."""

_ACQUIRE_SCRIPT = """
local time = redis.call('TIME')
local now = (tonumber(time[1]) * 1000) + math.floor(tonumber(time[2]) / 1000)
local expiry = now + tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
local global_count = redis.call('ZCARD', KEYS[1])
local account_count = redis.call('ZCARD', KEYS[2])
if global_count < tonumber(ARGV[2]) and account_count < tonumber(ARGV[3]) then
  redis.call('ZADD', KEYS[1], expiry, ARGV[4])
  redis.call('ZADD', KEYS[2], expiry, ARGV[4])
  redis.call('PEXPIRE', KEYS[1], ARGV[1] * 2)
  redis.call('PEXPIRE', KEYS[2], ARGV[1] * 2)
  return {1, redis.call('ZCARD', KEYS[1]), redis.call('ZCARD', KEYS[2])}
end
return 0
"""

_RELEASE_SCRIPT = """
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""

_RENEW_SCRIPT = """
local time = redis.call('TIME')
local now = (tonumber(time[1]) * 1000) + math.floor(tonumber(time[2]) / 1000)
local global_expiry = redis.call('ZSCORE', KEYS[1], ARGV[1])
local account_expiry = redis.call('ZSCORE', KEYS[2], ARGV[1])
if not global_expiry or not account_expiry
  or tonumber(global_expiry) <= now or tonumber(account_expiry) <= now then
  return 0
end
local expiry = now + tonumber(ARGV[2])
redis.call('ZADD', KEYS[1], 'XX', expiry, ARGV[1])
redis.call('ZADD', KEYS[2], 'XX', expiry, ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[2] * 2)
redis.call('PEXPIRE', KEYS[2], ARGV[2] * 2)
return 1
"""


def _limit(setting_name, ceiling):
    try:
        value = int(getattr(settings, setting_name, 1))
    except (TypeError, ValueError):
        value = 1
    return max(1, min(ceiling, value))


def configured_limits():
    """Return limits clamped to the safety ceilings specified for this service."""
    return (
        _limit("INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT", 4),
        _limit("INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT", 2),
    )


def _permit_lease_ms():
    """Keep permits valid beyond either configured provider HTTP timeout."""
    timeouts = []
    for name in ("META_HTTP_TIMEOUT_SECONDS", "INSTAGRAM_HTTP_TIMEOUT_SECONDS"):
        try:
            timeouts.append(max(1, int(getattr(settings, name, 30))))
        except (TypeError, ValueError):
            timeouts.append(30)
    return max(120_000, (max(timeouts) + 60) * 1000)


def _redis_client():
    backend = caches["default"]
    # Django's RedisCache backend exposes the configured Redis client through
    # this method. Do not fall back to a process-local semaphore: that would
    # violate the cross-worker limit.
    return backend._cache.get_client(write=True)


def _account_key(account_id):
    digest = hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()
    return f"insights:{{meta-insights}}:account:{digest}"


class InsightsPermitLeaseGroup:
    """Renew all permits in one request group with a single bounded thread."""

    def __init__(self, *, cancel_event=None, renew_interval_seconds=None):
        self.cancel_event = cancel_event or threading.Event()
        self._renew_interval_seconds = renew_interval_seconds
        self._lock = threading.RLock()
        self._active = {}
        self._lost_tokens = set()
        self._thread = None
        self._wake_event = threading.Event()

    def _renew_loop(self):
        while True:
            with self._lock:
                if not self._active:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    return
                lease_ms = max(entry[3] for entry in self._active.values())
                interval = self._renew_interval_seconds or min(
                    _DEFAULT_RENEW_INTERVAL_SECONDS,
                    max(0.05, lease_ms / 3000),
                )
            self._wake_event.wait(interval)
            self._wake_event.clear()
            with self._lock:
                if not self._active:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    return
                entries = list(self._active.items())
                for token, (client, global_key, account_key, token_lease_ms) in entries:
                    if token in self._lost_tokens:
                        continue
                    try:
                        renewed = client.eval(
                            _RENEW_SCRIPT, 2, global_key, account_key,
                            token, token_lease_ms,
                        )
                        if not renewed:
                            self._lost_tokens.add(token)
                            self.cancel_event.set()
                            logger.error("Insights request permit ownership expired; stopping new requests.")
                    except Exception:
                        # Fail closed for new submissions. Existing HTTP calls
                        # may settle; their tokens still expire if Redis stays down.
                        self._lost_tokens.add(token)
                        self.cancel_event.set()
                        # Do not include Redis exception text in logs; client
                        # exceptions may contain connection details.
                        logger.error("Insights request permit renewal failed; stopping new requests.")

    def register(self, *, token, client, global_key, account_key, lease_ms):
        with self._lock:
            self._active[token] = (client, global_key, account_key, lease_ms)
            self._lost_tokens.discard(token)
            self._wake_event.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._renew_loop,
                    name="insights-permit-renewal",
                    daemon=True,
                )
                self._thread.start()

    def release(self, *, token, client, global_key, account_key):
        # Serialize release against renewal. The UUID member is unique to this
        # acquisition, so stale owners cannot remove another worker's permit.
        with self._lock:
            try:
                client.eval(_RELEASE_SCRIPT, 2, global_key, account_key, token)
            except Exception:
                # Expiry reclaims abandoned permits if release cannot reach Redis.
                logger.warning("Insights request permit release failed; permit will expire.")
            self._active.pop(token, None)
            self._lost_tokens.discard(token)
            self._wake_event.set()


@contextmanager
def insights_request_permit(account_id, *, lease_group=None, cancel_event=None):
    """Acquire one global and per-account Redis permit or fail closed.

    An unavailable Redis coordinator raises; callers map that to the existing
    durable temporary-error retry path rather than sending an unbounded call.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise InsightsRequestCancelled("Request group stopped before permit acquisition.")
    lease_group = lease_group or InsightsPermitLeaseGroup(cancel_event=cancel_event)
    lease_ms = _permit_lease_ms()
    started = time.monotonic()
    acquired = None
    registered = False
    try:
        client = _redis_client()
        account_key = _account_key(account_id)
        token = uuid.uuid4().hex
        global_limit, account_limit = configured_limits()
        while True:
            acquired = client.eval(
                _ACQUIRE_SCRIPT,
                2,
                _GLOBAL_KEY,
                account_key,
                lease_ms,
                global_limit,
                account_limit,
                token,
            )
            if acquired and int(acquired[0]) == 1:
                break
            if cancel_event is not None and cancel_event.is_set():
                raise InsightsRequestCancelled("Request group stopped while waiting for a permit.")
            if time.monotonic() - started >= _ACQUIRE_TIMEOUT_SECONDS:
                raise TimeoutError("Insights request capacity was not available.")
            time.sleep(0.05)
        lease_group.register(
            token=token, client=client, global_key=_GLOBAL_KEY,
            account_key=account_key, lease_ms=lease_ms,
        )
        registered = True
        if cancel_event is not None and cancel_event.is_set():
            raise InsightsRequestCancelled("Request group stopped before provider submission.")
    except InsightsRequestCancelled as exc:
        exc.permit_wait_seconds = max(0.0, time.monotonic() - started)
        if acquired and int(acquired[0]) == 1:
            if registered:
                lease_group.release(
                    token=token, client=client, global_key=_GLOBAL_KEY,
                    account_key=account_key,
                )
            else:
                try:
                    client.eval(_RELEASE_SCRIPT, 2, _GLOBAL_KEY, account_key, token)
                except Exception:
                    pass
        raise
    except Exception as exc:
        permit_wait_seconds = max(0.0, time.monotonic() - started)
        if acquired and int(acquired[0]) == 1:
            if registered:
                lease_group.release(
                    token=token, client=client, global_key=_GLOBAL_KEY,
                    account_key=account_key,
                )
            else:
                try:
                    client.eval(_RELEASE_SCRIPT, 2, _GLOBAL_KEY, account_key, token)
                except Exception:
                    pass
        coordinator_error = InsightsRequestCoordinatorError(
            "Insights request capacity coordination failed."
        )
        coordinator_error.permit_wait_seconds = permit_wait_seconds
        raise coordinator_error from exc
    try:
        yield {
            "global_in_flight": int(acquired[1]),
            "account_in_flight": int(acquired[2]),
            "permit_wait_seconds": max(0.0, time.monotonic() - started),
        }
    finally:
        lease_group.release(
            token=token, client=client, global_key=_GLOBAL_KEY,
            account_key=account_key,
        )
