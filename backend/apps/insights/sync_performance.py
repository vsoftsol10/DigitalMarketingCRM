"""Opt-in, failure-safe instrumentation for the durable Insights sync pipeline."""

import contextvars
import functools
import json
import logging
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone as datetime_timezone

from django.conf import settings
from django.db import connections, transaction


logger = logging.getLogger("apps.insights.sync_performance")
_lifecycle_logger = logging.getLogger("apps.insights.sync_lifecycle")
_active_sync = contextvars.ContextVar("insights_sync_performance", default=None)
_active_startup = contextvars.ContextVar("insights_sync_startup_performance", default=None)
_active_startup_phases = contextvars.ContextVar("insights_sync_startup_phases", default=())
_SENSITIVE_KEY = re.compile(
    r"token|secret|authorization|password|credential|cookie|parameter|"
    r"headers?|payload|sql|caption|email|username|permalink|provider_media_id|"
    r"request_url|request_path",
    re.IGNORECASE,
)
_SAFE_SQL_MEASUREMENT_KEYS = {"sql_query_count", "sql_cumulative_ms"}
_LIFECYCLE_EVENT_FIELDS = {
    "work_id",
    "stage",
    "generation",
    "dispatch_attempt",
    "reservation_timestamp",
    "dispatch_expiry_timestamp",
    "publish_started_at",
    "publish_completed_at",
    "publish_duration_ms",
    "publish_outcome",
    "exception_category",
    "dispatch_to_worker_ms",
    "task_id",
    "task_name",
    "worker_received_at",
    "worker_started_at",
    "claim_started_at",
    "claim_completed_at",
    "claim_duration_ms",
    "claim_outcome",
    "task_state",
    "task_completed_at",
    "recovery_reason",
    "recovery_attempt_number",
    "previous_status",
    "previous_task_id",
    "previous_dispatch_timestamp",
    "previous_work_updated_at",
    "batch_number",
    "handoff_count",
}


def is_sync_performance_enabled():
    try:
        return bool(getattr(settings, "INSIGHTS_SYNC_PERFORMANCE_LOGGING", False))
    except Exception:
        return False


def _utc_timestamp():
    return datetime.now(datetime_timezone.utc).isoformat()


def _sanitize(value):
    """Limit event values to safe JSON primitives and drop sensitive keys."""
    if isinstance(value, dict):
        return {
            str(key): _sanitize(item)
            for key, item in value.items()
            if (
                str(key).lower() in _SAFE_SQL_MEASUREMENT_KEYS
                or not _SENSITIVE_KEY.search(str(key))
            )
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value[:25]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:160]
    return str(value)[:160]


def emit_sync_event(event, *, sync_state_id=None, **fields):
    """Emit one structured event; logging must never affect sync execution."""
    if not is_sync_performance_enabled():
        return
    try:
        record = {
            "event": str(event),
            "timestamp": _utc_timestamp(),
            "sync_state_id": str(sync_state_id) if sync_state_id else None,
            **fields,
        }
        logger.info("INSIGHTS_SYNC_PERFORMANCE %s", json.dumps(_sanitize(record), sort_keys=True))
    except Exception:
        return


def emit_sync_lifecycle_event(event, *, sync_state_id=None, **fields):
    """Log allowlisted task lifecycle metadata independently of perf logging."""
    try:
        record = {
            "event": str(event),
            "timestamp": _utc_timestamp(),
            "sync_state_id": str(sync_state_id)[:160] if sync_state_id else None,
        }
        record.update({
            str(key): _sanitize(value)
            for key, value in fields.items()
            if str(key) in _LIFECYCLE_EVENT_FIELDS
        })
        _lifecycle_logger.info(
            "INSIGHTS_SYNC_LIFECYCLE %s",
            json.dumps(record, sort_keys=True),
        )
    except Exception:
        # Diagnostics must never change task dispatch or recovery behavior.
        return


class _StartupQueryCollector:
    """Count and time SQL without retaining statements, parameters, or values."""

    def __init__(self, request_id):
        self.request_id = request_id
        self.sync_state_id = None
        self.query_count = 0
        self.sql_seconds = 0.0
        self.statement_counts = {}
        self.phase_metrics = {}
        self.phase_durations_ms = {}

    def __call__(self, execute, sql, params, many, context):
        started = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            try:
                elapsed = max(0.0, time.perf_counter() - started)
                statement = str(sql).lstrip().split(None, 1)[0].lower() if sql else "other"
                if statement not in {"select", "insert", "update", "delete", "savepoint", "release", "rollback"}:
                    statement = "other"
                self.query_count += 1
                self.sql_seconds += elapsed
                self.statement_counts[statement] = self.statement_counts.get(statement, 0) + 1
                for frame in _active_startup_phases.get():
                    phase = frame["phase"]
                    metrics = self.phase_metrics.setdefault(
                        phase,
                        {"query_count": 0, "sql_seconds": 0.0, "statement_counts": {}},
                    )
                    metrics["query_count"] += 1
                    metrics["sql_seconds"] += elapsed
                    counts = metrics["statement_counts"]
                    counts[statement] = counts.get(statement, 0) + 1
            except Exception:
                # Query instrumentation must never alter database behavior.
                pass


def set_startup_sync_state_id(sync_state_id):
    """Attach the durable sync ID to subsequent startup timing events."""
    metrics = _active_startup.get()
    if metrics is not None:
        try:
            metrics.sync_state_id = str(sync_state_id) if sync_state_id else None
        except Exception:
            pass


@contextmanager
def startup_phase(phase, *, stage="request", sync_state_id=None):
    """Time one synchronous startup phase and its SQL, if request logging is active."""
    metrics = _active_startup.get()
    if metrics is None:
        yield
        return

    phase_name = str(phase)
    phase_frame = {"phase": phase_name, "stage": str(stage or "request")}
    phases = _active_startup_phases.get()
    phase_token = _active_startup_phases.set((*phases, phase_frame))
    started = time.perf_counter()
    before_queries = int(metrics.phase_metrics.get(phase_name, {}).get("query_count", 0))
    before_sql_seconds = float(metrics.phase_metrics.get(phase_name, {}).get("sql_seconds", 0.0))
    before_statement_counts = dict(
        metrics.phase_metrics.get(phase_name, {}).get("statement_counts", {})
    )
    try:
        yield
    finally:
        duration_ms = max(0.0, (time.perf_counter() - started) * 1000)
        sql_metrics = metrics.phase_metrics.get(phase_name, {})
        current_statement_counts = sql_metrics.get("statement_counts", {})
        statement_counts = {
            name: max(0, count - before_statement_counts.get(name, 0))
            for name, count in current_statement_counts.items()
            if count - before_statement_counts.get(name, 0)
        }
        metrics.phase_durations_ms[phase_name] = (
            metrics.phase_durations_ms.get(phase_name, 0.0) + duration_ms
        )
        emit_sync_event(
            "INSIGHTS_SYNC_STARTUP_PHASE",
            sync_state_id=sync_state_id or metrics.sync_state_id,
            request_id=metrics.request_id,
            stage=phase_frame["stage"],
            phase=phase_name,
            duration_ms=round(duration_ms, 3),
            query_count=max(0, int(sql_metrics.get("query_count", 0)) - before_queries),
            sql_cumulative_ms=round(
                max(0.0, float(sql_metrics.get("sql_seconds", 0.0)) - before_sql_seconds) * 1000,
                3,
            ),
            statement_counts=statement_counts,
        )
        try:
            _active_startup_phases.reset(phase_token)
        except Exception:
            pass


class _MeasuredAtomic:
    """Timing wrapper that delegates directly to Django's unchanged atomic block."""

    def __init__(self, phase, *, stage="request", sync_state_id=None, **atomic_kwargs):
        self.phase = phase
        self.stage = stage
        self.sync_state_id = sync_state_id
        self.atomic = transaction.atomic(**atomic_kwargs)
        self.phase_context = None
        self.started = None
        self.query_count_at_start = 0
        self.sql_seconds_at_start = 0.0

    def __enter__(self):
        metrics = _active_startup.get()
        if metrics is not None:
            self.phase_context = startup_phase(
                self.phase,
                stage=self.stage,
                sync_state_id=self.sync_state_id,
            )
            self.phase_context.__enter__()
            self.started = time.perf_counter()
            self.query_count_at_start = metrics.query_count
            self.sql_seconds_at_start = metrics.sql_seconds
        try:
            return self.atomic.__enter__()
        except BaseException as exc:
            if self.phase_context is not None:
                try:
                    self.phase_context.__exit__(type(exc), exc, exc.__traceback__)
                except Exception:
                    pass
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        if _active_startup.get() is None:
            return self.atomic.__exit__(exc_type, exc_value, traceback)
        exit_started = time.perf_counter()
        try:
            return self.atomic.__exit__(exc_type, exc_value, traceback)
        finally:
            metrics = _active_startup.get()
            if metrics is not None and self.started is not None:
                atomic_exit_ms = (time.perf_counter() - exit_started) * 1000
                callback_ms = metrics.phase_durations_ms.get(
                    "on_commit_dispatch_callback", 0.0,
                )
                emit_sync_event(
                    "INSIGHTS_SYNC_STARTUP_TRANSACTION",
                    sync_state_id=self.sync_state_id or metrics.sync_state_id,
                    request_id=metrics.request_id,
                    stage=str(self.stage or "request"),
                    transaction=self.phase,
                    transaction_duration_ms=round((time.perf_counter() - self.started) * 1000, 3),
                    atomic_exit_duration_ms=round(atomic_exit_ms, 3),
                    atomic_exit_excluding_dispatch_callback_estimate_ms=round(
                        max(0.0, atomic_exit_ms - callback_ms), 3,
                    ),
                    query_count=max(0, metrics.query_count - self.query_count_at_start),
                    sql_cumulative_ms=round(
                        max(0.0, metrics.sql_seconds - self.sql_seconds_at_start) * 1000,
                        3,
                    ),
                )
            if self.phase_context is not None:
                try:
                    self.phase_context.__exit__(exc_type, exc_value, traceback)
                except Exception:
                    pass


def measured_atomic(phase, *, stage="request", sync_state_id=None, **atomic_kwargs):
    """Return an instrumented wrapper around the same Django atomic boundary."""
    return _MeasuredAtomic(
        phase,
        stage=stage,
        sync_state_id=sync_state_id,
        **atomic_kwargs,
    )


def instrument_sync_startup_request(view_method):
    """Scope SQL/timing capture to the Insights sync POST only, when enabled."""
    @functools.wraps(view_method)
    def wrapped(self, request, *args, **kwargs):
        if not is_sync_performance_enabled():
            return view_method(self, request, *args, **kwargs)

        metrics = _StartupQueryCollector(uuid.uuid4().hex)
        token = _active_startup.set(metrics)
        started = time.perf_counter()
        response = None
        outcome = "success"
        db_wrapper = None
        try:
            try:
                db_wrapper = connections["default"].execute_wrapper(metrics)
                db_wrapper.__enter__()
            except Exception:
                # If query timing cannot be attached, still run the request and
                # retain phase timing rather than failing the endpoint.
                db_wrapper = None
            response = view_method(self, request, *args, **kwargs)
            return response
        except BaseException:
            outcome = "error"
            raise
        finally:
            if db_wrapper is not None:
                try:
                    db_wrapper.__exit__(None, None, None)
                except Exception:
                    pass
            try:
                response_data = getattr(response, "data", None)
                response_body = response_data.get("data") if isinstance(response_data, dict) else None
                if isinstance(response_body, dict) and response_body.get("sync_state_id"):
                    metrics.sync_state_id = str(response_body["sync_state_id"])
                emit_sync_event(
                    "INSIGHTS_SYNC_STARTUP_REQUEST_COMPLETED",
                    sync_state_id=metrics.sync_state_id,
                    request_id=metrics.request_id,
                    stage="request",
                    outcome=outcome,
                    response_status=getattr(response, "status_code", None),
                    total_duration_ms=round((time.perf_counter() - started) * 1000, 3),
                    sql_query_count=metrics.query_count,
                    sql_cumulative_ms=round(metrics.sql_seconds * 1000, 3),
                    statement_counts=metrics.statement_counts,
                )
            except Exception:
                pass
            try:
                _active_startup.reset(token)
            except Exception:
                pass

    return wrapped


@contextmanager
def sync_performance_scope(*, sync_state_id, stage, task_id=None, retry_count=0):
    """Attach correlation metadata and a task-local request sequence to this work."""
    if not is_sync_performance_enabled():
        yield None
        return
    scope = {
        "sync_state_id": str(sync_state_id) if sync_state_id else None,
        "stage": str(stage or "unknown"),
        "task_id": str(task_id) if task_id else None,
        "retry_count": max(0, int(retry_count or 0)),
        "request_sequence": 0,
        "measurements": {},
    }
    token = _active_sync.set(scope)
    try:
        yield scope
    finally:
        try:
            _active_sync.reset(token)
        except Exception:
            pass


def current_sync_scope():
    return _active_sync.get()


def record_sync_measurement(name, duration_seconds):
    scope = _active_sync.get()
    if scope is None:
        return
    try:
        scope["measurements"][str(name)] = (
            scope["measurements"].get(str(name), 0.0) + max(0.0, float(duration_seconds))
        )
    except Exception:
        return


def sync_measurements(scope=None):
    try:
        return dict((scope or _active_sync.get() or {}).get("measurements", {}))
    except Exception:
        return {}


def sync_request_count(scope=None):
    try:
        return int((scope or _active_sync.get() or {}).get("request_sequence", 0))
    except Exception:
        return 0


def emit_meta_request(
    *, provider, operation, method, duration_seconds, response_status=None,
    pacing_wait_seconds=None, failure_category=None,
):
    """Record safe request metadata while a durable Insights stage is active."""
    scope = _active_sync.get()
    if scope is None or not is_sync_performance_enabled():
        return
    try:
        scope["request_sequence"] += 1
        emit_sync_event(
            "INSIGHTS_META_REQUEST_COMPLETED",
            sync_state_id=scope.get("sync_state_id"),
            provider=provider,
            stage=scope.get("stage"),
            task_id=scope.get("task_id"),
            request_sequence=scope["request_sequence"],
            request_sequence_scope="stage_task",
            operation=operation,
            http_method=method,
            request_duration_ms=round(max(0.0, duration_seconds) * 1000, 3),
            response_status=response_status,
            retry_count=scope.get("retry_count", 0),
            failure_category=failure_category,
            redis_pacing_wait_ms=(
                round(max(0.0, pacing_wait_seconds) * 1000, 3)
                if pacing_wait_seconds is not None else None
            ),
        )
    except Exception:
        return


def elapsed_since(timestamp):
    """Return elapsed milliseconds from a trusted ISO timestamp, or None."""
    if not timestamp:
        return None
    try:
        value = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime_timezone.utc)
        return round(max(0.0, (datetime.now(datetime_timezone.utc) - value).total_seconds()) * 1000, 3)
    except (TypeError, ValueError, OverflowError):
        return None


def classify_provider_failure(error):
    """Map provider exceptions to safe categories without retaining their text."""
    try:
        status = getattr(error, "status_code", None)
        payload = getattr(error, "error_payload", None)
        details = payload.get("error", payload) if isinstance(payload, dict) else {}
        code = details.get("code") if isinstance(details, dict) else None
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = None
        if status == 429 or code in {4, 17, 32, 613}:
            return "rate_limited"
        if status == 401 or code == 190:
            return "invalid_credential"
        if isinstance(status, int) and status >= 500:
            return "provider_server_error"
        if isinstance(status, int):
            return "provider_client_error"
        name = type(error).__name__.lower()
        if "timeout" in name or "connection" in name or "requestexception" in name:
            return "transport_error"
        return "provider_error"
    except Exception:
        return "provider_error"


def classify_provider_success():
    return None


def request_operation(path, params=None, *, provider):
    """Classify a provider endpoint without logging IDs, paths, or parameters."""
    try:
        parts = [part for part in str(path).strip("/").split("/") if part]
        last = parts[-1].lower() if parts else ""
        metrics = str((params or {}).get("metric", "")).lower()
        if last in {"media", "posts"}:
            return "media_list"
        if last == "insights":
            if provider == "instagram":
                return "account_insights" if any(
                    metric in metrics
                    for metric in ("accounts_engaged", "follows_and_unfollows")
                ) else "media_insights"
            return "account_insights" if "page_" in metrics else "media_insights"
        if len(parts) <= 1:
            return "account_profile"
        return "graph_get"
    except Exception:
        return "graph_request"
