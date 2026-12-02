"""Opt-in, request-scoped timing for the Insights snapshot read APIs."""

import json
import logging
import re
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import connections
from django.urls import Resolver404, resolve


logger = logging.getLogger("apps.insights.performance")
_active_metrics = ContextVar("insights_read_performance_metrics", default=None)
_active_stage = ContextVar("insights_read_performance_stage", default=None)
_TARGET_ENDPOINTS = frozenset({
    "insights-organization-account-list",
    "insights-account-report",
    "insights-account-snapshot-content",
})
_TABLE_PATTERN = re.compile(r"\bFROM\s+([\w.\"]+)", re.IGNORECASE)


class _RequestMetrics:
    def __init__(self, request_id, endpoint):
        self.request_id = request_id
        self.endpoint = endpoint
        self.query_durations_ms = []
        self.query_kinds = Counter()
        self.query_kind_durations_ms = defaultdict(float)
        self.stages_ms = defaultdict(float)
        self.stage_counts = Counter()

    def add_query(self, sql, duration_ms):
        stage = _active_stage.get()
        query_kind = _query_kind(sql, self.endpoint, stage)
        match = _TABLE_PATTERN.search(sql)
        table = match.group(1).replace('"', "") if match else "unknown"
        self.query_durations_ms.append({
            "index": len(self.query_durations_ms) + 1,
            "duration_ms": round(duration_ms, 3),
            "kind": query_kind,
            "table": table,
        })
        self.query_kinds[query_kind] += 1
        self.query_kind_durations_ms[query_kind] += duration_ms

    def add_stage(self, name, duration_ms):
        self.stages_ms[name] += duration_ms
        self.stage_counts[name] += 1


def _query_kind(sql, endpoint, stage):
    normalized = " ".join(sql.lower().split())
    if endpoint == "insights-organization-account-list" and (
        "socialaccount" in normalized or "social_accounts" in normalized
    ):
        return "account_lookup"
    if stage and stage != "content_pagination":
        return stage
    if endpoint == "insights-account-snapshot-content":
        if "count(" in normalized or "count (" in normalized:
            return "content_pagination_count"
        if "insights_content_snapshot" in normalized and "limit" in normalized:
            return "content_page_retrieval"
    if stage:
        return stage
    if normalized.startswith("select"):
        return "select"
    if normalized.startswith("insert"):
        return "insert"
    if normalized.startswith("update"):
        return "update"
    if normalized.startswith("delete"):
        return "delete"
    return "other"


def record_operation_duration(name, duration_ms):
    """Record an already measured stage when this request is being sampled."""
    metrics = _active_metrics.get()
    if metrics is None:
        return
    try:
        metrics.add_stage(name, duration_ms)
    except Exception:
        # Diagnostics must never change the result of a read request.
        return


@contextmanager
def measure_operation(name):
    """Accumulate a named operation duration for the active request only."""
    metrics = _active_metrics.get()
    if metrics is None:
        yield
        return

    started = time.perf_counter()
    stage_token = _active_stage.set(name)
    try:
        yield
    finally:
        _active_stage.reset(stage_token)
        try:
            metrics.add_stage(name, (time.perf_counter() - started) * 1000)
        except Exception:
                pass


class InsightsReadPerformanceMiddleware:
    """Measure only the three explicitly requested Insights GET endpoints."""

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def endpoint_for_path(path):
        try:
            match = resolve(path)
        except Resolver404:
            return None
        endpoint = match.url_name
        return endpoint if endpoint in _TARGET_ENDPOINTS else None

    @staticmethod
    def _acquire_connection(connection):
        was_open = connection.connection is not None
        if was_open:
            return was_open, 0.0
        started = time.perf_counter()
        connection.ensure_connection()
        return was_open, (time.perf_counter() - started) * 1000

    @staticmethod
    def _query_wrapper(metrics):
        def wrapper(execute, sql, params, many, context):
            started = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                try:
                    metrics.add_query(sql, (time.perf_counter() - started) * 1000)
                except Exception:
                    # Do not let malformed SQL metadata or diagnostics affect the query.
                    pass
        return wrapper

    def __call__(self, request):
        from django.conf import settings

        if not getattr(settings, "INSIGHTS_PERFORMANCE_LOGGING", False) or request.method != "GET":
            return self.get_response(request)

        endpoint = self.endpoint_for_path(request.path_info)
        if endpoint is None:
            return self.get_response(request)

        started = time.perf_counter()
        metrics = _RequestMetrics(uuid.uuid4().hex, endpoint)
        request.insights_performance_request_id = metrics.request_id
        metrics_token = _active_metrics.set(metrics)
        connection_ms = None
        connection_was_open = None
        connection_error = None
        response_status = None
        db_connection = connections["default"]
        try:
            with db_connection.execute_wrapper(self._query_wrapper(metrics)):
                try:
                    connection_was_open, connection_ms = self._acquire_connection(db_connection)
                except Exception as exc:
                    # The endpoint should still run normally and report its own DB error.
                    connection_error = type(exc).__name__

                try:
                    response = self.get_response(request)
                    response_status = getattr(response, "status_code", None)
                    try:
                        response["X-Request-ID"] = metrics.request_id
                    except Exception:
                        pass
                    return response
                except Exception:
                    raise
        finally:
            total_ms = (time.perf_counter() - started) * 1000
            _active_metrics.reset(metrics_token)
            try:
                queries = metrics.query_durations_ms
                record = {
                    "event": "insights_read_api_performance",
                    "request_id": metrics.request_id,
                    "endpoint": endpoint,
                    "status_code": response_status,
                    "total_duration_ms": round(total_ms, 3),
                    "connection_was_open": connection_was_open,
                    "connection_acquisition_ms": (
                        round(connection_ms, 3) if connection_ms is not None else None
                    ),
                    "connection_acquisition_error": connection_error,
                    "sql_query_count": len(queries),
                    "sql_cumulative_ms": round(sum(item["duration_ms"] for item in queries), 3),
                    "sql_queries": queries,
                    "slowest_queries": sorted(
                        queries, key=lambda item: item["duration_ms"], reverse=True
                    )[:5],
                    "query_kind_counts": dict(metrics.query_kinds),
                    "query_kind_durations_ms": {
                        name: round(value, 3)
                        for name, value in metrics.query_kind_durations_ms.items()
                    },
                    "operation_durations_ms": {
                        name: round(value, 3) for name, value in metrics.stages_ms.items()
                    },
                    "operation_counts": dict(metrics.stage_counts),
                }
                logger.info("INSIGHTS_READ_API_PERFORMANCE %s", json.dumps(record, sort_keys=True))
            except Exception:
                # Logging and aggregation failures must not affect the API response.
                pass
