import json
from contextlib import contextmanager
from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse

from .performance import InsightsReadPerformanceMiddleware, _query_kind, measure_operation


class _FakeConnection:
    def __init__(self):
        self.connection = None
        self.active_wrapper = None

    def ensure_connection(self):
        self.connection = object()

    @contextmanager
    def execute_wrapper(self, wrapper):
        previous = self.active_wrapper
        self.active_wrapper = wrapper
        try:
            yield
        finally:
            self.active_wrapper = previous

    def execute(self, sql, params=None):
        def execute_query(_sql, _params, _many, _context):
            return "query-result"

        if self.active_wrapper is None:
            return execute_query(sql, params, False, {})
        return self.active_wrapper(execute_query, sql, params, False, {})


class InsightsReadPerformanceMiddlewareTests(SimpleTestCase):
    organization_id = "ORG-PERF-TEST"
    account_id = "00000000-0000-4000-8000-000000000001"

    def setUp(self):
        self.factory = RequestFactory()
        self.fake_connection = _FakeConnection()
        self.target_path = reverse(
            "insights-account-report",
            kwargs={
                "organization_id": self.organization_id,
                "social_account_id": self.account_id,
            },
        )

    def _run_instrumented_request(self, path=None, callback=None):
        request = self.factory.get(path or self.target_path)
        middleware = InsightsReadPerformanceMiddleware(
            callback or (lambda _request: HttpResponse("ok")),
        )
        with patch("apps.insights.performance.connections", {"default": self.fake_connection}):
            return middleware(request)

    def test_only_three_insights_read_routes_are_selected(self):
        target_routes = (
            ("insights-organization-account-list", {"organization_id": self.organization_id}),
            ("insights-account-report", {
                "organization_id": self.organization_id,
                "social_account_id": self.account_id,
            }),
            ("insights-account-snapshot-content", {
                "organization_id": self.organization_id,
                "social_account_id": self.account_id,
            }),
        )

        for route_name, kwargs in target_routes:
            with self.subTest(route=route_name):
                path = reverse(route_name, kwargs=kwargs)
                self.assertEqual(
                    InsightsReadPerformanceMiddleware.endpoint_for_path(path),
                    route_name,
                )

        self.assertIsNone(
            InsightsReadPerformanceMiddleware.endpoint_for_path("/api/insights/organizations/"),
        )
        self.assertIsNone(
            InsightsReadPerformanceMiddleware.endpoint_for_path("/api/organizations/"),
        )

    def test_content_count_and_page_queries_receive_distinct_labels(self):
        count_sql = 'SELECT COUNT(*) FROM "insights_content_snapshot_items"'
        page_sql = 'SELECT "insights_content_snapshot_items"."id" FROM "insights_content_snapshot_items" LIMIT 10'
        self.assertEqual(
            _query_kind(count_sql, "insights-account-snapshot-content", "content_pagination"),
            "content_pagination_count",
        )
        self.assertEqual(
            _query_kind(page_sql, "insights-account-snapshot-content", "content_pagination"),
            "content_page_retrieval",
        )
        self.assertEqual(
            _query_kind(
                'SELECT * FROM "social_accounts_socialaccount"',
                "insights-organization-account-list",
                "serializer_execution",
            ),
            "account_lookup",
        )
        self.assertEqual(
            _query_kind(
                'SELECT * FROM "social_accounts_socialaccount"',
                "insights-organization-account-list",
                "serializer_execution",
            ),
            "account_lookup",
        )

    @override_settings(INSIGHTS_PERFORMANCE_LOGGING=True)
    def test_captures_query_count_timing_and_operation_without_logging_parameters(self):
        private_marker = "PERF_TEST_SECRET_PARAMETER_DO_NOT_LOG"

        def response_with_query(_request):
            with measure_operation("test_operation"):
                self.fake_connection.execute("SELECT %s", [private_marker])
            return HttpResponse("ok")

        with self.assertLogs("apps.insights.performance", level="INFO") as captured:
            response = self._run_instrumented_request(callback=response_with_query)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["X-Request-ID"])
        self.assertNotIn(private_marker, "\n".join(captured.output))
        record_text = captured.output[0].split("INSIGHTS_READ_API_PERFORMANCE ", 1)[1]
        record = json.loads(record_text)
        self.assertEqual(record["endpoint"], "insights-account-report")
        self.assertEqual(record["sql_query_count"], 1)
        self.assertGreaterEqual(record["sql_queries"][0]["duration_ms"], 0)
        self.assertIn("test_operation", record["operation_durations_ms"])
        self.assertEqual(record["request_id"], response["X-Request-ID"])
        self.assertNotIn("params", record)
        self.assertNotIn("sql", record)

    @override_settings(INSIGHTS_PERFORMANCE_LOGGING=False)
    def test_disabled_instrumentation_emits_no_performance_log(self):
        def response_with_query(_request):
            self.fake_connection.execute("SELECT 1")
            return HttpResponse("ok")

        with self.assertNoLogs("apps.insights.performance", level="INFO"):
            response = self._run_instrumented_request(callback=response_with_query)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Request-ID", response)

    @override_settings(INSIGHTS_PERFORMANCE_LOGGING=True)
    def test_non_target_route_is_not_instrumented(self):
        def response_with_query(_request):
            self.fake_connection.execute("SELECT 1")
            return HttpResponse("ok")

        with self.assertNoLogs("apps.insights.performance", level="INFO"):
            response = self._run_instrumented_request(
                path="/api/insights/organizations/",
                callback=response_with_query,
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Request-ID", response)

    @override_settings(INSIGHTS_PERFORMANCE_LOGGING=True)
    def test_connection_instrumentation_failure_does_not_break_response(self):
        with (
            patch.object(
                InsightsReadPerformanceMiddleware,
                "_acquire_connection",
                side_effect=RuntimeError("diagnostic-only failure"),
            ),
            self.assertLogs("apps.insights.performance", level="INFO") as captured,
        ):
            response = self._run_instrumented_request()

        self.assertEqual(response.status_code, 200)
        record_text = captured.output[0].split("INSIGHTS_READ_API_PERFORMANCE ", 1)[1]
        record = json.loads(record_text)
        self.assertEqual(record["connection_acquisition_error"], "RuntimeError")

    @override_settings(INSIGHTS_PERFORMANCE_LOGGING=True)
    def test_query_timing_instrumentation_failure_does_not_break_response(self):
        def response_with_query(_request):
            self.fake_connection.execute("SELECT 1")
            return HttpResponse("ok")

        with (
            patch(
                "apps.insights.performance._RequestMetrics.add_query",
                side_effect=RuntimeError("diagnostic-only failure"),
            ),
            self.assertLogs("apps.insights.performance", level="INFO"),
        ):
            response = self._run_instrumented_request(callback=response_with_query)

        self.assertEqual(response.status_code, 200)
