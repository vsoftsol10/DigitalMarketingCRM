import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .sync_performance import (
    emit_meta_request,
    emit_sync_event,
    record_sync_measurement,
    sync_request_count,
    sync_measurements,
    sync_performance_scope,
)


class InsightsSyncPerformanceTests(SimpleTestCase):
    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=True)
    def test_instagram_graph_get_records_http_and_pacer_timings(self):
        from apps.integrations.instagram.client import InstagramAPIClient

        client = InstagramAPIClient.__new__(InstagramAPIClient)
        client.timeout = 10
        client.last_pacer_wait_seconds = 0.125
        client.last_http_duration_seconds = 0.0
        client.last_http_status_code = None
        client.last_response_parse_duration_seconds = 0.0
        response = SimpleNamespace(
            status_code=200,
            ok=True,
            headers={},
            json=lambda: {"data": []},
        )

        with self.assertLogs("apps.insights.sync_performance", level="INFO") as captured:
            with sync_performance_scope(sync_state_id="sync-http", stage="content"):
                with patch.object(client, "_pace_graph_request"), patch(
                    "apps.integrations.instagram.client.requests.get", return_value=response
                ):
                    result = client.graph_get(
                        "/media-123/insights",
                        access_token="never-log-this",
                        params={"metric": "reach"},
                    )

        record = json.loads(captured.output[0].split("INSIGHTS_SYNC_PERFORMANCE ", 1)[1])
        self.assertEqual(result, {"data": []})
        self.assertEqual(record["provider"], "instagram")
        self.assertEqual(record["operation"], "media_insights")
        self.assertEqual(record["response_status"], 200)
        self.assertEqual(record["redis_pacing_wait_ms"], 125.0)
        self.assertNotIn("never-log-this", captured.output[0])

    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=True)
    def test_facebook_meta_get_records_request_timing_without_credentials(self):
        from apps.integrations.meta.client import MetaAPIClient

        client = MetaAPIClient()
        response = SimpleNamespace(
            status_code=200,
            ok=True,
            json=lambda: {"data": []},
        )
        with self.assertLogs("apps.insights.sync_performance", level="INFO") as captured:
            with sync_performance_scope(sync_state_id="sync-meta", stage="account"):
                with patch(
                    "apps.integrations.meta.client.requests.get", return_value=response
                ):
                    result = client.get(
                        "/page-123/insights",
                        access_token="never-log-this",
                        params={"metric": "page_follows"},
                    )

        record = json.loads(captured.output[0].split("INSIGHTS_SYNC_PERFORMANCE ", 1)[1])
        self.assertEqual(result, {"data": []})
        self.assertEqual(record["provider"], "facebook")
        self.assertEqual(record["operation"], "account_insights")
        self.assertEqual(record["response_status"], 200)
        self.assertNotIn("never-log-this", captured.output[0])

    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=True)
    def test_events_are_structured_and_correlated_with_request_sequence(self):
        with self.assertLogs("apps.insights.sync_performance", level="INFO") as captured:
            with sync_performance_scope(
                sync_state_id="sync-123", stage="content", task_id="task-1", retry_count=2
            ) as scope:
                emit_meta_request(
                    provider="instagram",
                    operation="media_insights",
                    method="GET",
                    duration_seconds=0.25,
                    response_status=200,
                    pacing_wait_seconds=0.1,
                )
                emit_meta_request(
                    provider="instagram",
                    operation="media_list",
                    method="GET",
                    duration_seconds=0.4,
                    response_status=200,
                    pacing_wait_seconds=0.0,
                )
                record_sync_measurement("metrics_persistence_seconds", 0.3)
                self.assertEqual(sync_request_count(scope), 2)

        first = json.loads(captured.output[0].split("INSIGHTS_SYNC_PERFORMANCE ", 1)[1])
        second = json.loads(captured.output[1].split("INSIGHTS_SYNC_PERFORMANCE ", 1)[1])
        self.assertEqual(first["event"], "INSIGHTS_META_REQUEST_COMPLETED")
        self.assertEqual(first["sync_state_id"], "sync-123")
        self.assertEqual(first["request_sequence"], 1)
        self.assertEqual(first["request_sequence_scope"], "stage_task")
        self.assertEqual(first["request_duration_ms"], 250.0)
        self.assertEqual(first["redis_pacing_wait_ms"], 100.0)
        self.assertEqual(first["retry_count"], 2)
        self.assertEqual(second["request_sequence"], 2)
        self.assertEqual(sync_measurements(scope)["metrics_persistence_seconds"], 0.3)

    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=True)
    def test_sensitive_values_are_excluded_without_dropping_sql_timing_fields(self):
        with self.assertLogs("apps.insights.sync_performance", level="INFO") as captured:
            emit_sync_event(
                "INSIGHTS_SNAPSHOT_PERSISTED",
                sync_state_id="sync-456",
                sql_query_count=8,
                sql_cumulative_ms=12.5,
                access_token="must-not-appear",
                sql="SELECT secret_data",
                provider_media_id="private-id",
            )

        output = captured.output[0]
        record = json.loads(output.split("INSIGHTS_SYNC_PERFORMANCE ", 1)[1])
        self.assertEqual(record["sql_query_count"], 8)
        self.assertEqual(record["sql_cumulative_ms"], 12.5)
        self.assertNotIn("must-not-appear", output)
        self.assertNotIn("SELECT secret_data", output)
        self.assertNotIn("private-id", output)
        self.assertNotIn("access_token", record)

    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=False)
    def test_disabled_instrumentation_emits_no_log(self):
        with patch("apps.insights.sync_performance.logger.info") as log_info:
            emit_sync_event("INSIGHTS_SYNC_REQUESTED", sync_state_id="sync-789")
            with sync_performance_scope(sync_state_id="sync-789", stage="account"):
                emit_meta_request(
                    provider="facebook",
                    operation="account_insights",
                    method="GET",
                    duration_seconds=1,
                )
        log_info.assert_not_called()

    @override_settings(INSIGHTS_SYNC_PERFORMANCE_LOGGING=True)
    def test_instrumentation_logging_failure_never_escapes_to_sync(self):
        with patch(
            "apps.insights.sync_performance.logger.info",
            side_effect=RuntimeError("logging unavailable"),
        ):
            emit_sync_event("INSIGHTS_SYNC_COMPLETED", sync_state_id="sync-999")
            with sync_performance_scope(sync_state_id="sync-999", stage="content"):
                emit_meta_request(
                    provider="instagram",
                    operation="media_list",
                    method="GET",
                    duration_seconds=0.1,
                )
