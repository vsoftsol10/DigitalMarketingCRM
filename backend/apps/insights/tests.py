import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import requests
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.urls import reverse
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.integrations.instagram.exceptions import InstagramAPIError, InstagramIntegrationError
from apps.integrations.meta.client import MetaAPIClient
from apps.integrations.meta.exceptions import MetaAPIError, MetaIntegrationError
from apps.organizations.models import Organization
from apps.social_accounts.models import (
    SocialAccount,
    SocialAccountStatus,
    SocialPlatform,
)
from .models import (
    InsightsAccountSnapshot,
    InsightsContentSnapshotItem,
    InsightsMediaSnapshot,
    InsightsSnapshotSlot,
    InsightsSyncState,
    InsightsSyncStatus,
    InsightsSyncWork,
    InsightsSyncWorkStage,
    InsightsSyncWorkStatus,
)
from .providers import (
    CONTENT_PAGE_SIZE,
    MAX_CONTENT_PAGES_PER_REQUEST,
    _make_content_cursor,
    fetch_provider_insights,
)


class FacebookContentDiagnosticLogTests(SimpleTestCase):
    def test_permission_error_logs_allowlisted_metadata_and_keeps_normalized_result(self):
        from .sync_service import _facebook_content_provider_failure

        claim = {
            "sync_state_id": "sync-state-safe-id",
            "work_id": "work-safe-id",
            "stage": "content",
        }
        error = MetaAPIError(
            "Raw exception secret must not be logged",
            status_code=403,
            error_payload={
                "error": {
                    "code": 200,
                    "error_subcode": 10,
                    "type": "OAuthException",
                    "message": (
                        "Permissions error access_token=DIAG_ACCESS_SECRET "
                        "Bearer DIAG_BEARER_SECRET "
                        "https://meta.example/posts?access_token=DIAG_URL_SECRET "
                        "12345678901234 user@example.test"
                    ),
                    "fbtrace_id": "TRACE_ABC123",
                    "private_payload_field": "DIAG_RAW_PAYLOAD_SECRET",
                },
            },
        )

        with (
            patch("apps.insights.sync_service.mark_content_sync_terminal") as mark_terminal,
            self.assertLogs("apps.insights.sync_service", level="WARNING") as captured,
        ):
            result = _facebook_content_provider_failure(
                claim,
                error,
                social_account_id="social-account-safe-id",
            )

        self.assertEqual(result, {"status": "partial", "error_code": "permission_required"})
        mark_terminal.assert_called_once_with(
            claim=claim,
            status=InsightsSyncStatus.PARTIAL,
            error_code="permission_required",
            reason="pages_read_engagement",
        )
        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        rendered = record.getMessage()
        self.assertIn("operation=facebook_page_posts", rendered)
        self.assertIn("social_account_id=social-account-safe-id", rendered)
        self.assertIn("sync_state_id=sync-state-safe-id", rendered)
        self.assertIn("work_id=work-safe-id", rendered)
        self.assertIn("stage=CONTENT", rendered)
        self.assertIn("http_status=403", rendered)
        self.assertIn("meta_error_code=200", rendered)
        self.assertIn("meta_error_subcode=10", rendered)
        self.assertIn("meta_error_type=OAuthException", rendered)
        self.assertIn("fbtrace_id=TRACE_ABC123", rendered)
        self.assertIn("normalized_classification=permission_required", rendered)
        logged_message = json.loads(
            rendered.split("meta_error_message=", 1)[1].split(" fbtrace_id=", 1)[0]
        )
        self.assertLessEqual(len(logged_message), 300)
        self.assertIn("access_token=[redacted]", logged_message)
        self.assertIn("Bearer [redacted]", logged_message)
        self.assertIn("[redacted-url]", logged_message)
        self.assertIn("[redacted-id]", logged_message)
        self.assertIn("[redacted-email]", logged_message)
        self.assertFalse(hasattr(record, "operation"))
        for sensitive_value in (
            "DIAG_ACCESS_SECRET",
            "DIAG_BEARER_SECRET",
            "DIAG_URL_SECRET",
            "DIAG_RAW_PAYLOAD_SECRET",
            "12345678901234",
            "user@example.test",
            "Raw exception secret",
        ):
            self.assertNotIn(sensitive_value, rendered)

    def test_missing_diagnostic_fields_render_as_unknown(self):
        from .sync_service import _facebook_content_provider_failure

        with (
            patch("apps.insights.sync_service.mark_content_sync_terminal"),
            self.assertLogs("apps.insights.sync_service", level="WARNING") as captured,
        ):
            _facebook_content_provider_failure(
                {"stage": "content"},
                MetaAPIError("No response metadata."),
                social_account_id=None,
            )

        rendered = captured.records[0].getMessage()
        for field in (
            "social_account_id",
            "sync_state_id",
            "work_id",
            "http_status",
            "meta_error_code",
            "meta_error_subcode",
            "meta_error_type",
            "fbtrace_id",
        ):
            self.assertIn(f"{field}=unknown", rendered)
        self.assertIn("meta_error_message=null", rendered)


class InsightsTaskClaimArgumentTests(SimpleTestCase):
    def test_account_task_passes_sync_state_id_to_claim(self):
        from .tasks import sync_account_insights_task

        with patch("apps.insights.tasks.claim_stage_work", return_value=None) as claim_stage:
            result = sync_account_insights_task.run(
                work_id="work-id",
                generation=3,
                sync_state_id="state-id",
            )

        self.assertEqual(result, {"status": "not_claimed"})
        self.assertEqual(claim_stage.call_args.kwargs["sync_state_id"], "state-id")

    def test_content_task_passes_sync_state_id_to_claim(self):
        from .tasks import sync_instagram_content_batch_task

        with patch("apps.insights.tasks.claim_stage_work", return_value=None) as claim_stage:
            result = sync_instagram_content_batch_task.run(
                work_id="work-id",
                generation=3,
                sync_state_id="state-id",
                stage="content",
            )

        self.assertEqual(result, {"status": "not_claimed"})
        self.assertEqual(claim_stage.call_args.kwargs["sync_state_id"], "state-id")


class InsightsContentInstrumentationTests(SimpleTestCase):
    def test_instagram_client_renews_lease_during_long_provider_request(self):
        from .sync_service import _HeartbeatInstagramClient

        underlying = SimpleNamespace(
            graph_get=Mock(side_effect=lambda *args, **kwargs: time.sleep(1.1) or {"ok": True})
        )
        client = _HeartbeatInstagramClient(underlying, {"work_id": "work", "generation": 1})
        with (
            patch("apps.insights.sync_service.INSIGHTS_WORK_HEARTBEAT_INTERVAL_SECONDS", 1),
            patch("apps.insights.sync_service.heartbeat_stage_work") as heartbeat,
        ):
            result = client.graph_get("media/insights", access_token="test-token")

        self.assertEqual(result, {"ok": True})
        self.assertGreaterEqual(heartbeat.call_count, 2)
        self.assertEqual(client.heartbeat_stats()["heartbeat_count"], heartbeat.call_count)

    def test_instagram_client_uses_one_due_heartbeat_for_multiple_short_requests(self):
        from .sync_service import _HeartbeatInstagramClient

        underlying = SimpleNamespace(graph_get=Mock(return_value={"ok": True}))
        client = _HeartbeatInstagramClient(underlying, {"work_id": "work", "generation": 1})
        with (
            patch("apps.insights.sync_service.INSIGHTS_WORK_HEARTBEAT_INTERVAL_SECONDS", 60),
            patch("apps.insights.sync_service.heartbeat_stage_work") as heartbeat,
        ):
            client.graph_get("one", access_token="test-token")
            client.graph_get("two", access_token="test-token")

        heartbeat.assert_called_once()

    def test_parallel_provider_calls_share_one_lease_heartbeat_coordinator(self):
        from .sync_service import _HeartbeatInstagramClient, _LeaseHeartbeatCoordinator

        coordinator = _LeaseHeartbeatCoordinator({"work_id": "work", "generation": 1})
        renew_loop = Mock(wraps=coordinator._renew_during_group)
        coordinator._renew_during_group = renew_loop
        clients = [
            _HeartbeatInstagramClient(
                SimpleNamespace(graph_get=Mock(side_effect=lambda *args, **kwargs: time.sleep(0.05) or {"ok": True})),
                {"work_id": "work", "generation": 1},
                heartbeat=coordinator,
            )
            for _ in range(2)
        ]
        with patch("apps.insights.sync_service.heartbeat_stage_work") as heartbeat:
            threads = [
                threading.Thread(target=client.graph_get, args=("media/insights",), kwargs={"access_token": "safe"})
                for client in clients
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        heartbeat.assert_called_once()
        renew_loop.assert_called_once()

    def test_instagram_client_does_not_return_provider_result_after_lost_lease(self):
        from .sync_service import _HeartbeatInstagramClient

        underlying = SimpleNamespace(graph_get=Mock(return_value={"ok": True}))
        client = _HeartbeatInstagramClient(underlying, {"work_id": "work", "generation": 1})
        with patch(
            "apps.insights.sync_service.heartbeat_stage_work",
            side_effect=RuntimeError("stale claim"),
        ), self.assertRaisesRegex(RuntimeError, "stale claim"):
            client.graph_get("media/insights", access_token="test-token")

        underlying.graph_get.assert_not_called()

    @patch("apps.integrations.instagram.client.requests.get")
    def test_instagram_http_timing_log_is_sanitized_and_response_is_unchanged(self, get):
        from apps.integrations.instagram.client import InstagramAPIClient

        client = InstagramAPIClient.__new__(InstagramAPIClient)
        client.timeout = 10
        client._pace_graph_request = Mock()
        client.last_pacer_wait_seconds = 0.0
        expected_response = {"data": [{"name": "reach", "values": [{"value": 7}]}]}
        response = Mock(status_code=200)
        client._handle_response = Mock(return_value=expected_response)
        get.return_value = response

        with self.assertLogs("apps.integrations.instagram.client", level="DEBUG") as captured:
            result = client.graph_get(
                "private-account-id/media",
                access_token="LATENCY_TEST_SECRET_TOKEN",
                params={"after": "PRIVATE_PROVIDER_CURSOR", "caption": "PRIVATE_POST_TEXT"},
            )

        self.assertIs(result, expected_response)
        rendered = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("operation=instagram_media_list", rendered)
        self.assertIn("http_status=200", rendered)
        self.assertNotIn("LATENCY_TEST_SECRET_TOKEN", rendered)
        self.assertNotIn("PRIVATE_PROVIDER_CURSOR", rendered)
        self.assertNotIn("PRIVATE_POST_TEXT", rendered)
        self.assertNotIn("private-account-id", rendered)

    def test_low_level_http_debug_logs_redact_tokens_and_authorization(self):
        access_token = "HTTP_LOG_ACCESS_TOKEN_SECRET"
        bearer_token = "HTTP_LOG_BEARER_TOKEN_SECRET"

        with self.assertLogs("urllib3.connectionpool", level="DEBUG") as captured:
            logging.getLogger("urllib3.connectionpool").debug(
                "GET https://graph.example.test/path?access_token=%s HTTP/1.1 200 42",
                access_token,
            )
        access_log = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("access_token=[redacted]", access_log)
        self.assertIn("HTTP/1.1 200 42", access_log)
        self.assertNotIn(access_token, access_log)

        with self.assertLogs("http.client", level="DEBUG") as captured:
            logging.getLogger("http.client").debug(
                "send: Authorization: Bearer %s Cookie: session=private-cookie",
                bearer_token,
            )
        auth_log = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("Authorization: [redacted]", auth_log)
        self.assertIn("Cookie: [redacted]", auth_log)
        self.assertNotIn(bearer_token, auth_log)
        self.assertNotIn("private-cookie", auth_log)


class FacebookPostInsightsParserTests(SimpleTestCase):
    @staticmethod
    def capture_diagnostic_shape(test_case, value, provider_metric="post_reactions_by_type_total"):
        from .sync_service import _facebook_post_insight_shape_diagnostic

        point = {"value": value}
        values = [point]
        with test_case.assertLogs("apps.insights.sync_service", level="WARNING") as captured:
            _facebook_post_insight_shape_diagnostic(
                provider_metric=provider_metric,
                period="lifetime",
                values=values,
                point=point,
                duplicate_name=False,
                classification="malformed_metric_response",
            )
        rendered = captured.records[0].getMessage()
        fields = {}
        for part in rendered.split(" "):
            if "=" in part:
                name, field_value = part.split("=", 1)
                fields[name] = field_value
        return fields, rendered

    @staticmethod
    def capture_shape_only(test_case, response):
        from .sync_service import _parse_facebook_post_insights

        with test_case.assertLogs("apps.insights.sync_service", level="WARNING") as captured:
            parsed = _parse_facebook_post_insights(response)
        fields = {}
        for part in captured.records[0].getMessage().split(" "):
            if "=" in part:
                name, value = part.split("=", 1)
                fields[name] = value
        return parsed, fields

    def test_lifetime_metrics_are_mapped_without_post_engagement(self):
        from .sync_service import _parse_facebook_post_insights

        parsed = _parse_facebook_post_insights({"data": [
            {"name": "post_total_media_view_unique", "period": "lifetime", "values": [{"value": 0}]},
            {"name": "post_media_view", "period": "lifetime", "values": [{"value": 24}]},
            {"name": "post_reactions_by_type_total", "period": "lifetime", "values": [{"value": {"like": 3}}]},
            {"name": "post_clicks", "period": "lifetime", "values": [{"value": 7}]},
            {"name": "post_clicks_by_type", "period": "lifetime", "values": [{"value": {"link clicks": 2}}]},
        ]})

        self.assertEqual(parsed["reach"]["value"], 0)
        self.assertEqual(parsed["reach"]["provider_metric"], "post_total_media_view_unique")
        self.assertEqual(parsed["reach"]["measurement"], "unique_media_viewers")
        self.assertEqual(parsed["reach"]["period"], "lifetime")
        self.assertEqual(parsed["views"]["value"], 24)
        self.assertEqual(parsed["views"]["provider_metric"], "post_media_view")
        self.assertEqual(parsed["reactions_by_type"]["value"], {"like": 3})
        self.assertEqual(parsed["reactions_by_type"]["provider_metric"], "post_reactions_by_type_total")
        self.assertEqual(parsed["clicks"]["value"], 7)
        self.assertEqual(parsed["clicks"]["provider_metric"], "post_clicks")
        self.assertEqual(parsed["clicks_by_type"]["value"], {"link clicks": 2})
        self.assertNotIn("engagement", parsed)

    def test_missing_metric_is_unavailable_with_provider_metadata(self):
        from .sync_service import _parse_facebook_post_insights

        parsed = _parse_facebook_post_insights({"data": [
            {"name": "post_media_view", "period": "lifetime", "values": [{"value": 5}]},
        ]})

        self.assertEqual(parsed["reach"]["availability"], "unavailable")
        self.assertIsNone(parsed["reach"]["value"])
        self.assertEqual(parsed["reach"]["reason"], "metric_not_returned")
        self.assertEqual(parsed["reach"]["provider_metric"], "post_total_media_view_unique")
        self.assertEqual(parsed["reach"]["period"], "lifetime")

    def test_malformed_metric_response_is_unavailable_not_zero(self):
        from .sync_service import _parse_facebook_post_insights

        parsed = _parse_facebook_post_insights({"data": [
            {"name": "post_total_media_view_unique", "period": "lifetime", "values": [{"value": "not-a-number"}]},
            {"name": "post_clicks", "period": "day", "values": [{"value": 3}]},
        ]})

        self.assertEqual(parsed["reach"]["availability"], "unavailable")
        self.assertEqual(parsed["reach"]["reason"], "malformed_metric_response")
        self.assertIsNone(parsed["reach"]["value"])
        self.assertEqual(parsed["clicks"]["availability"], "unavailable")
        self.assertEqual(parsed["clicks"]["reason"], "malformed_metric_response")

    def test_malformed_top_level_response_marks_metrics_unavailable(self):
        from .sync_service import _parse_facebook_post_insights

        parsed = _parse_facebook_post_insights({"data": None})

        self.assertTrue(all(metric["availability"] == "unavailable" for metric in parsed.values()))
        self.assertTrue(all(metric["reason"] == "malformed_insights_response" for metric in parsed.values()))

    def test_malformed_breakdown_logs_shape_without_values(self):
        private_marker = 8675309
        response = {"data": [
            {
                "name": "post_reactions_by_type_total",
                "period": "lifetime",
                "values": [{"value": [private_marker, "not-numeric"]}],
            },
        ]}

        parsed, shape = self.capture_shape_only(self, response)

        self.assertEqual(shape["metric"], "post_reactions_by_type_total")
        self.assertEqual(shape["period"], "lifetime")
        self.assertEqual(shape["values_type"], "list")
        self.assertEqual(shape["values_is_list"], "true")
        self.assertEqual(shape["values_length"], "1")
        self.assertEqual(shape["value_key_exists"], "true")
        self.assertEqual(shape["value_type"], "list")
        self.assertEqual(shape["value_shape"], "list")
        self.assertEqual(shape["numeric_leaf_count"], "1")
        self.assertEqual(shape["duplicate_metric_name"], "false")
        self.assertEqual(shape["normalized_classification"], "malformed_metric_response")
        self.assertNotIn(str(private_marker), str(shape))
        self.assertNotIn("not-numeric", str(shape))
        self.assertEqual(parsed["reactions_by_type"]["availability"], "unavailable")
        self.assertEqual(parsed["reactions_by_type"]["reason"], "malformed_metric_response")
        self.assertIsNone(parsed["reactions_by_type"]["value"])

    def test_nested_breakdown_diagnostic_logs_only_allowlisted_structure(self):
        unsafe_key = "post_message_private-marker"
        response = {"data": [
            {
                "name": "post_reactions_by_type_total",
                "period": "lifetime",
                "values": [{"value": {
                    "love": {unsafe_key: [17, "caption-marker", None]},
                    "like": {"total": 9},
                }}],
            },
        ]}

        _, shape = self.capture_shape_only(self, response)

        self.assertEqual(shape["top_level_key_count"], "2")
        self.assertEqual(shape["top_level_key_names"], "LIKE,LOVE")
        self.assertEqual(shape["nested_dict_count"], "2")
        self.assertEqual(shape["nested_list_count"], "1")
        self.assertEqual(shape["numeric_leaf_count"], "1")
        self.assertEqual(shape["string_leaf_count"], "0")
        self.assertEqual(shape["null_leaf_count"], "0")
        self.assertEqual(shape["max_depth"], "2+")
        self.assertEqual(shape["list_lengths"], "depth2:3")
        self.assertEqual(shape["nested_keys_known_metric_categories"], "false")
        self.assertNotIn(unsafe_key, str(shape))
        self.assertNotIn("caption-marker", str(shape))
        self.assertNotIn("17", str(shape))
        self.assertNotIn("9", str(shape))

    def test_unrecognized_breakdown_keys_are_not_logged(self):
        response = {"data": [
            {
                "name": "post_reactions_by_type_total",
                "period": "lifetime",
                "values": [{"value": {"user supplied text": "not-numeric"}}],
            },
        ]}

        _, shape = self.capture_shape_only(self, response)

        self.assertEqual(shape["top_level_key_count"], "1")
        self.assertEqual(shape["top_level_key_names"], "omitted")
        self.assertNotIn("user supplied text", str(shape))

    def test_structural_diagnostic_helper_shapes_never_include_metric_values(self):
        cases = (
            (
                "flat_dict",
                {"LIKE": 31415, "LOVE": 27182},
                {"top_level_key_count": "2", "top_level_key_names": "LIKE,LOVE", "numeric_leaf_count": "2", "nested_keys_known_metric_categories": "true"},
                ("31415", "27182"),
            ),
            (
                "nested_dict",
                {"LIKE": {"private_key": 12345}},
                {"nested_dict_count": "1", "numeric_leaf_count": "1", "max_depth": "2", "nested_keys_known_metric_categories": "false"},
                ("12345", "private_key"),
            ),
            (
                "nested_list",
                {"LOVE": [333, 444]},
                {"nested_list_count": "1", "list_lengths": "depth1:2", "numeric_leaf_count": "2", "max_depth": "2"},
                ("333", "444"),
            ),
            (
                "mixed_values",
                {"LIKE": 555, "LOVE": [666, "private-label", None], "WOW": {"private_key": 777}},
                {"nested_dict_count": "1", "nested_list_count": "1", "numeric_leaf_count": "3", "string_leaf_count": "1", "null_leaf_count": "1"},
                ("555", "666", "777", "private-label", "private_key"),
            ),
            (
                "empty_dict",
                {},
                {"top_level_key_count": "0", "top_level_key_names": "empty", "numeric_leaf_count": "0", "max_depth": "0"},
                (),
            ),
            (
                "null",
                None,
                {"value_shape": "null", "value_type": "null", "max_depth": "0", "top_level_key_count": "0"},
                (),
            ),
            (
                "unexpected_key",
                {"private-user-label": 98765},
                {"top_level_key_names": "omitted", "numeric_leaf_count": "1"},
                ("private-user-label", "98765"),
            ),
            (
                "excessive_nesting",
                {"LIKE": {"LOVE": {"WOW": 87654}}},
                {"max_depth": "2+", "nested_keys_known_metric_categories": "true"},
                ("87654",),
            ),
        )

        for label, value, expected_fields, forbidden in cases:
            with self.subTest(shape=label):
                fields, rendered = self.capture_diagnostic_shape(self, value)
                for name, expected in expected_fields.items():
                    self.assertEqual(fields[name], expected)
                for item in forbidden:
                    self.assertNotIn(item, rendered)
                self.assertIn("normalized_classification=malformed_metric_response", rendered)

    def test_missing_and_empty_breakdown_values_are_not_coerced(self):
        from .sync_service import _parse_facebook_post_insights

        response = {"data": [
            {
                "name": "post_reactions_by_type_total",
                "period": "lifetime",
                "values": [{"period": "lifetime"}],
            },
            {
                "name": "post_clicks_by_type",
                "period": "lifetime",
                "values": [{"value": {}}],
            },
        ]}

        parsed = _parse_facebook_post_insights(response)

        self.assertEqual(parsed["reactions_by_type"]["reason"], "metric_not_returned")
        self.assertIsNone(parsed["reactions_by_type"]["value"])
        self.assertEqual(parsed["clicks_by_type"]["reason"], "malformed_metric_response")
        self.assertIsNone(parsed["clicks_by_type"]["value"])

    def test_duplicate_breakdown_entry_is_unavailable_and_flagged(self):
        from .sync_service import _parse_facebook_post_insights

        response = {"data": [
            {"name": "post_clicks_by_type", "period": "lifetime", "values": [{"value": {"x": 1}}]},
            {"name": "post_clicks_by_type", "period": "lifetime", "values": [{"value": {"y": 2}}]},
        ]}

        with self.assertLogs("apps.insights.sync_service", level="WARNING") as captured:
            parsed = _parse_facebook_post_insights(response)

        self.assertEqual(parsed["clicks_by_type"]["availability"], "unavailable")
        self.assertEqual(parsed["clicks_by_type"]["reason"], "malformed_metric_response")
        diagnostic = next(
            record.getMessage()
            for record in captured.records
            if "metric=post_clicks_by_type" in record.getMessage()
        )
        self.assertIn("duplicate_metric_name=true", diagnostic)


class InsightsSnapshotModelTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="insights-snapshot-owner@example.com",
            first_name="Snapshot Owner",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-INS-SNAPSHOT",
            name="Insights Snapshot Org",
            slug="insights-snapshot-org",
            industry="Retail",
            created_by=self.owner,
        )
        self.account = self.create_account("ig-account-1")

    def create_account(self, platform_account_id):
        return SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.INSTAGRAM,
            platform_account_id=platform_account_id,
            username=platform_account_id,
            status=SocialAccountStatus.CONNECTED,
            is_valid=True,
        )

    def test_account_snapshot_keeps_zero_and_enforces_live_range_uniqueness(self):
        snapshot = InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=date(2026, 8, 1),
            until=date(2026, 8, 31),
            api_version="v26.0",
            metrics={"reach": {"value": 0, "availability": "available", "reason": ""}},
            fetched_at=timezone.now(),
        )
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.metrics["reach"]["value"], 0)

        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsAccountSnapshot.objects.create(
                social_account=self.account,
                since=date(2026, 8, 1),
                until=date(2026, 8, 31),
                api_version="v26.0",
                metrics={},
                fetched_at=timezone.now(),
            )

    def test_account_snapshot_upsert_is_idempotent(self):
        from .sync_service import _save_account_snapshot

        for _ in range(2):
            _save_account_snapshot(
                account=self.account,
                since=date(2026, 8, 1),
                until=date(2026, 8, 31),
                metrics={"followers": {"value": 0, "availability": "available"}},
                follower_growth={"availability": "unavailable", "points": []},
                profile={"username": "test-account"},
            )

        self.assertEqual(InsightsAccountSnapshot.objects.filter(social_account=self.account).count(), 1)
        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        self.assertEqual(snapshot.metrics["followers"]["value"], 0)
        self.assertEqual(snapshot.profile_metadata["username"], "test-account")

    def test_partial_refresh_preserves_existing_account_snapshot(self):
        from .sync_service import _save_account_snapshot

        since = date(2026, 8, 1)
        until = date(2026, 8, 31)
        fetched_at = timezone.now() - timedelta(days=1)
        snapshot = InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=since,
            until=until,
            api_version="v26.0",
            metrics={"followers": {"value": 0, "availability": "available"}},
            follower_growth={"availability": "available", "points": []},
            profile_metadata={"username": "saved-profile"},
            fetched_at=fetched_at,
        )

        _save_account_snapshot(
            account=self.account,
            since=since,
            until=until,
            metrics={"followers": {"value": None, "availability": "unavailable"}},
            follower_growth={"availability": "unavailable", "points": []},
            profile={"username": "partial-refresh"},
            preserve_existing=True,
        )

        snapshot.refresh_from_db()
        self.assertEqual(snapshot.metrics["followers"]["value"], 0)
        self.assertEqual(snapshot.metrics["followers"]["availability"], "available")
        self.assertEqual(snapshot.profile_metadata["username"], "saved-profile")
        self.assertEqual(snapshot.fetched_at, fetched_at)

    def test_account_snapshot_rejects_reversed_date_range(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsAccountSnapshot.objects.create(
                social_account=self.account,
                since=date(2026, 9, 1),
                until=date(2026, 8, 31),
                api_version="v26.0",
                metrics={},
                fetched_at=timezone.now(),
            )

    def test_media_snapshot_is_unique_per_account_and_provider_media_id(self):
        values = {
            "social_account": self.account,
            "provider_media_id": "native-media-1",
            "api_version": "v26.0",
            "metrics": {"engagement": {"value": 0, "availability": "available", "reason": ""}},
            "fetched_at": timezone.now(),
        }
        media = InsightsMediaSnapshot.objects.create(**values)
        media.refresh_from_db()
        self.assertEqual(media.metrics["engagement"]["value"], 0)

        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsMediaSnapshot.objects.create(**values)

        other_account = self.create_account("ig-account-2")
        other_media = InsightsMediaSnapshot.objects.create(
            **{**values, "social_account": other_account},
        )
        self.assertNotEqual(media.social_account_id, other_media.social_account_id)

    def test_only_one_queued_or_syncing_state_per_account_range(self):
        values = {
            "social_account": self.account,
            "since": date(2026, 8, 1),
            "until": date(2026, 8, 31),
            "api_version": "v26.0",
            "status": InsightsSyncStatus.QUEUED,
        }
        InsightsSyncState.objects.create(**values)
        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsSyncState.objects.create(
                **{**values, "status": InsightsSyncStatus.SYNCING},
            )

        InsightsSyncState.objects.filter(**values).update(
            status=InsightsSyncStatus.COMPLETE,
        )
        queued = InsightsSyncState.objects.create(**values)
        self.assertEqual(queued.status, InsightsSyncStatus.QUEUED)
        self.assertEqual(queued.account_status, InsightsSyncStatus.QUEUED)
        self.assertEqual(queued.content_status, InsightsSyncStatus.QUEUED)

    def test_sync_state_enforces_date_range_and_progress_consistency(self):
        invalid_values = {
            "social_account": self.account,
            "since": date(2026, 9, 1),
            "until": date(2026, 8, 31),
            "api_version": "v26.0",
        }
        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsSyncState.objects.create(**invalid_values)

        with self.assertRaises(IntegrityError), transaction.atomic():
            InsightsSyncState.objects.create(
                **{
                    **invalid_values,
                    "since": date(2026, 8, 1),
                    "until": date(2026, 8, 31),
                    "items_discovered": 2,
                    "items_processed": 3,
                    "items_total": 4,
                },
            )


class FacebookNativeMetricSelectionTests(SimpleTestCase):
    @staticmethod
    def native_metric_points(*, provider_metric, period, values_by_date):
        return [
            {
                "date": end_date.isoformat(),
                "value": {
                    "value": value,
                    "availability": "available",
                    "period": period,
                    "provider_metric": provider_metric,
                    "source": "facebook",
                },
            }
            for end_date, value in values_by_date
        ]

    def select(self, points, *, provider_metric, label, period, until):
        from .sync_service import _facebook_native_metric

        return _facebook_native_metric(
            points,
            provider_metric=provider_metric,
            label=label,
            native_period=period,
            until=until,
        )

    def test_facebook_week_native_metric_selects_exact_until_date(self):
        until = date(2026, 10, 3)
        points = self.native_metric_points(
            provider_metric="page_media_view",
            period="week",
            values_by_date=[
                (date(2026, 9, 28), 1),
                (date(2026, 9, 29), 2),
                (date(2026, 9, 30), 3),
                (date(2026, 10, 1), 4),
                (date(2026, 10, 2), 5),
                (until, 6),
            ],
        )

        metric = self.select(
            points,
            provider_metric="page_media_view",
            label="Views",
            period="week",
            until=until,
        )

        self.assertEqual(metric["availability"], "available")
        self.assertEqual(metric["value"], 6)
        self.assertEqual(metric["period"], "week")
        self.assertEqual(metric["date"], until.isoformat())

    def test_facebook_week_native_metric_selection_is_independent_of_list_order(self):
        until = date(2026, 10, 3)
        points = self.native_metric_points(
            provider_metric="page_post_engagements",
            period="week",
            values_by_date=[
                (date(2026, 9, 28), 1),
                (date(2026, 9, 29), 2),
                (date(2026, 9, 30), 3),
                (date(2026, 10, 1), 4),
                (date(2026, 10, 2), 5),
                (until, 6),
            ],
        )

        metric = self.select(
            list(reversed(points)),
            provider_metric="page_post_engagements",
            label="Engagement",
            period="week",
            until=until,
        )

        self.assertEqual(metric["availability"], "available")
        self.assertEqual(metric["value"], 6)
        self.assertEqual(metric["date"], until.isoformat())

    def test_facebook_days_28_native_metric_selects_exact_until_among_multiple_points(self):
        from .sync_service import _facebook_native_reach_metric

        until = date(2026, 10, 3)
        points = self.native_metric_points(
            provider_metric="page_total_media_view_unique",
            period="days_28",
            values_by_date=[
                (date(2026, 9, 10), 10),
                (date(2026, 9, 24), 20),
                (until, 28),
            ],
        )

        metric = _facebook_native_reach_metric(
            points,
            provider_metric="page_total_media_view_unique",
            native_period="days_28",
            until=until,
        )

        self.assertEqual(metric["availability"], "available")
        self.assertEqual(metric["value"], 28)
        self.assertEqual(metric["period"], "days_28")
        self.assertEqual(metric["measurement"], "unique_media_viewers")

    def test_facebook_native_metric_without_until_candidate_is_unavailable(self):
        metric = self.select(
            self.native_metric_points(
                provider_metric="page_media_view",
                period="week",
                values_by_date=[(date(2026, 10, 1), 4), (date(2026, 10, 2), 5)],
            ),
            provider_metric="page_media_view",
            label="Views",
            period="week",
            until=date(2026, 10, 3),
        )

        self.assertEqual(metric["availability"], "unavailable")
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["reason"], "native_window_not_returned")

    def test_facebook_native_metric_duplicate_until_candidates_are_ambiguous(self):
        until = date(2026, 10, 3)
        metric = self.select(
            self.native_metric_points(
                provider_metric="page_media_view",
                period="week",
                values_by_date=[(until, 6), (until, 7)],
            ),
            provider_metric="page_media_view",
            label="Views",
            period="week",
            until=until,
        )

        self.assertEqual(metric["availability"], "unavailable")
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["reason"], "ambiguous_native_aggregate")

    def test_facebook_native_metric_preserves_exact_until_zero(self):
        until = date(2026, 10, 3)
        metric = self.select(
            self.native_metric_points(
                provider_metric="page_media_view",
                period="week",
                values_by_date=[(date(2026, 10, 2), 4), (until, 0)],
            ),
            provider_metric="page_media_view",
            label="Views",
            period="week",
            until=until,
        )

        self.assertEqual(metric["availability"], "available")
        self.assertEqual(metric["value"], 0)
        self.assertEqual(metric["date"], until.isoformat())

    def test_facebook_native_metric_still_validates_provider_period(self):
        until = date(2026, 10, 3)
        metric = self.select(
            self.native_metric_points(
                provider_metric="page_media_view",
                period="days_28",
                values_by_date=[(until, 8)],
            ),
            provider_metric="page_media_view",
            label="Views",
            period="week",
            until=until,
        )

        self.assertEqual(metric["availability"], "unavailable")
        self.assertEqual(metric["reason"], "malformed_metric_response")


class FacebookAccountSnapshotSyncTests(TestCase):
    since = date(2026, 9, 1)
    until = date(2026, 9, 7)

    def setUp(self):
        self.owner = User.objects.create_user(
            email="facebook-insights-sync@example.com",
            first_name="Facebook Insights",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-FB-INS-SYNC",
            name="Facebook Insights Org",
            slug="facebook-insights-org",
            industry="Retail",
            created_by=self.owner,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.FACEBOOK,
            platform_account_id="facebook-page-1",
            username="facebook-page",
            status=SocialAccountStatus.CONNECTED,
            is_valid=True,
        )
        self.state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
        )
        self.work = InsightsSyncWork.objects.create(
            sync_state=self.state,
            stage=InsightsSyncWorkStage.ACCOUNT,
            generation=1,
            status=InsightsSyncWorkStatus.DISPATCHED,
        )
        self.content_work = InsightsSyncWork.objects.create(
            sync_state=self.state,
            stage=InsightsSyncWorkStage.CONTENT,
            generation=1,
            status=InsightsSyncWorkStatus.PENDING,
            next_attempt_at=timezone.now(),
        )

    def insights_payload(self, *, omit=(), engagement_values=None, view_values=None):
        number_of_days = (self.until - self.since).days + 1
        all_metrics = {
            "page_follows": list(range(5, 5 + number_of_days)),
            "page_post_engagements": engagement_values or list(range(11, 11 + number_of_days)),
            "page_media_view": view_values or list(range(20, 20 + number_of_days)),
        }
        return {"data": [
            {
                "name": name,
                "period": "day",
                "values": [
                    {
                        "value": value,
                        "end_time": f"{(self.since + timedelta(days=index)).isoformat()}T07:00:00+0000",
                    }
                    for index, value in enumerate(values)
                ],
            }
            for name, values in all_metrics.items()
            if name not in omit
        ]}

    def native_metrics_payload(
        self, *, period, reach_value=6, engagement_value=107,
        views_value=207, omit=(), end_dates=None, value_step=0,
    ):
        values = {
            "page_total_media_view_unique": reach_value,
            "page_post_engagements": engagement_value,
            "page_media_view": views_value,
        }
        end_dates = end_dates or [self.until]
        return {"data": [
            {
                "name": name,
                "period": period,
                "values": [
                    {
                        "value": value + index * value_step,
                        "end_time": f"{end_date.isoformat()}T07:00:00+0000",
                    }
                    for index, end_date in enumerate(end_dates)
                ],
            }
            for name, value in values.items()
            if name not in omit
        ]}

    def run_account_task(self, meta_client, *, credential="facebook-page-token"):
        from .tasks import sync_account_insights_task

        with (
            patch("apps.insights.sync_service.MetaCredentialService.get_access_token", return_value=credential) as token_resolver,
            patch("apps.insights.sync_service.MetaAPIClient", return_value=meta_client),
        ):
            result = sync_account_insights_task.run(work_id=str(self.work.id), generation=1)
        self.token_resolver = token_resolver
        return result

    def test_account_task_persists_v26_metric_mapping_and_preserves_daily_followers(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {
                "id": "facebook-page-1",
                "name": "Coffee Page",
                "followers_count": 123,
                "picture": {"data": {"url": "https://example.test/page.png"}},
            },
            self.insights_payload(),
            self.native_metrics_payload(
                period="week",
                end_dates=[self.since + timedelta(days=offset) for offset in range(1, 7)],
                value_step=1,
            ),
        ]
        result = self.run_account_task(client)

        self.assertEqual(result["status"], "complete")
        self.token_resolver.assert_called_once_with(social_account=self.account)
        client.get.assert_any_call(
            "/facebook-page-1/insights",
            access_token="facebook-page-token",
            params={
                "metric": "page_follows",
                "period": "day",
                "since": self.since.isoformat(),
                "until": self.until.isoformat(),
            },
        )
        client.get.assert_any_call(
            "/facebook-page-1/insights",
            access_token="facebook-page-token",
            params={
                "metric": "page_total_media_view_unique,page_post_engagements,page_media_view",
                "period": "week",
                "since": self.since.isoformat(),
                "until": self.until.isoformat(),
            },
        )
        snapshot = InsightsAccountSnapshot.objects.get(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
        )
        self.assertEqual(snapshot.metrics["followers"]["value"], 123)
        self.assertEqual(snapshot.metrics["followers"]["provider_metric"], "followers_count")
        self.assertEqual(snapshot.metrics["followers"]["period"], "current")
        self.assertEqual(snapshot.metrics["engagement"]["value"], 112)
        self.assertEqual(snapshot.metrics["engagement"]["provider_metric"], "page_post_engagements")
        self.assertEqual(snapshot.metrics["engagement"]["period"], "week")
        self.assertNotIn("aggregation", snapshot.metrics["engagement"])
        self.assertEqual(snapshot.metrics["views"]["value"], 212)
        self.assertEqual(snapshot.metrics["views"]["provider_metric"], "page_media_view")
        self.assertEqual(snapshot.metrics["views"]["period"], "week")
        self.assertNotIn("aggregation", snapshot.metrics["views"])
        self.assertEqual(snapshot.metrics["reach"]["value"], 11)
        self.assertEqual(snapshot.metrics["reach"]["provider_metric"], "page_total_media_view_unique")
        self.assertEqual(snapshot.metrics["reach"]["measurement"], "unique_media_viewers")
        self.assertEqual(snapshot.metrics["reach"]["period"], "week")
        from .serializers import MetricValueSerializer

        serialized_reach = MetricValueSerializer(snapshot.metrics["reach"]).data
        self.assertEqual(serialized_reach["date"], "2026-09-07")
        self.assertEqual(serialized_reach["measurement"], "unique_media_viewers")
        self.assertEqual(
            MetricValueSerializer(snapshot.metrics["engagement"]).data["period"],
            "week",
        )
        self.assertEqual(snapshot.profile_metadata["followers_count"], 123)
        self.assertEqual(snapshot.follower_growth["current_value"]["value"], 123)
        self.assertEqual(len(snapshot.follower_growth["points"]), 7)
        self.assertEqual(snapshot.follower_growth["change"]["value"], None)
        self.state.refresh_from_db()
        self.work.refresh_from_db()
        self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.QUEUED)
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)

    def test_facebook_account_snapshot_upsert_is_idempotent(self):
        from .sync_service import _save_account_snapshot

        for _ in range(2):
            _save_account_snapshot(
                account=self.account,
                since=self.since,
                until=self.until,
                api_version="v26.0",
                metrics={"reach": {"value": 6, "availability": "available"}},
                follower_growth={"availability": "unavailable", "points": []},
                profile={"id": "facebook-page-1"},
            )

        self.assertEqual(
            InsightsAccountSnapshot.objects.filter(
                social_account=self.account,
                since=self.since,
                until=self.until,
                api_version="v26.0",
            ).count(),
            1,
        )

    def test_successful_facebook_refresh_updates_snapshot_and_merges_metric_envelopes(self):
        old_fetched_at = timezone.now() - timedelta(days=2)
        previous_state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            status=InsightsSyncStatus.COMPLETE,
            account_status=InsightsSyncStatus.COMPLETE,
            content_status=InsightsSyncStatus.COMPLETE,
            account_completed_at=old_fetched_at,
        )
        old_reach = {
            "value": 88,
            "availability": "available",
            "reason": "",
            "provider_metric": "page_total_media_view_unique",
            "period": "week",
            "measurement": "unique_media_viewers",
        }
        snapshot = InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            metrics={
                "reach": old_reach,
                "engagement": {
                    "value": None,
                    "availability": "unavailable",
                    "reason": "old_reason",
                    "provider_metric": "page_post_engagements",
                    "period": "week",
                },
                "views": {
                    "value": None,
                    "availability": "unavailable",
                    "reason": "old_reason",
                    "provider_metric": "page_media_view",
                    "period": "week",
                },
                "followers": {
                    "value": 123,
                    "availability": "available",
                    "provider_metric": "followers_count",
                    "period": "current",
                },
                "preserved_extra": {"value": 7, "availability": "available"},
            },
            follower_growth={"availability": "available", "points": [{"date": "old"}]},
            profile_metadata={"id": "facebook-page-1", "name": "Old Page Name"},
            fetched_at=old_fetched_at,
            sync_state=previous_state,
        )
        snapshot_id = snapshot.id
        slot = InsightsSnapshotSlot.objects.create(
            social_account=self.account,
            duration_days=7,
            published_account_sync_state=previous_state,
            published_content_sync_state=previous_state,
            active_sync_state=self.state,
        )
        old_snapshot_values = (snapshot.metrics.copy(), snapshot.fetched_at, snapshot.profile_metadata.copy())
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "name": "Coffee Page", "followers_count": 125},
            self.insights_payload(),
            self.native_metrics_payload(
                period="week",
                omit={"page_total_media_view_unique", "page_media_view"},
            ),
        ]

        result = self.run_account_task(client)

        snapshot.refresh_from_db()
        self.state.refresh_from_db()
        new_snapshot = InsightsAccountSnapshot.objects.get(sync_state=self.state)
        slot.refresh_from_db()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(snapshot.id, snapshot_id)
        self.assertEqual(
            (snapshot.metrics, snapshot.fetched_at, snapshot.profile_metadata),
            old_snapshot_values,
        )
        self.assertNotEqual(self.state.id, previous_state.id)
        self.assertEqual(new_snapshot.sync_state_id, self.state.id)
        self.assertGreater(new_snapshot.fetched_at, old_fetched_at)
        self.assertEqual(new_snapshot.fetched_at, self.state.account_completed_at)
        self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(slot.published_account_sync_state_id, self.state.id)
        self.assertEqual(slot.active_sync_state_id, self.state.id)
        self.assertEqual(
            InsightsAccountSnapshot.objects.filter(
                social_account=self.account,
                since=self.since,
                until=self.until,
                api_version="v26.0",
                is_deleted=False,
            ).count(),
            2,
        )
        self.assertEqual(snapshot.metrics["reach"], old_reach)
        self.assertEqual(new_snapshot.metrics["reach"], old_reach)
        self.assertEqual(new_snapshot.metrics["engagement"]["value"], 107)
        self.assertEqual(new_snapshot.metrics["engagement"]["period"], "week")
        self.assertEqual(new_snapshot.metrics["views"]["value"], None)
        self.assertEqual(new_snapshot.metrics["views"]["reason"], "native_window_not_returned")
        self.assertEqual(new_snapshot.metrics["views"]["period"], "week")
        self.assertEqual(new_snapshot.metrics["followers"]["value"], 125)
        self.assertEqual(new_snapshot.metrics["preserved_extra"]["value"], 7)
        self.assertEqual(new_snapshot.profile_metadata["name"], "Coffee Page")
        client.get.assert_any_call(
            "/facebook-page-1/insights",
            access_token="facebook-page-token",
            params={
                "metric": "page_total_media_view_unique,page_post_engagements,page_media_view",
                "period": "week",
                "since": self.since.isoformat(),
                "until": self.until.isoformat(),
            },
        )

    def test_successful_facebook_28_day_refresh_persists_native_metrics(self):
        self.until = self.since + timedelta(days=27)
        self.state.until = self.until
        self.state.save(update_fields=("until", "updated_at"))
        old_fetched_at = timezone.now() - timedelta(days=2)
        previous_state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            status=InsightsSyncStatus.COMPLETE,
            account_status=InsightsSyncStatus.COMPLETE,
            content_status=InsightsSyncStatus.COMPLETE,
            account_completed_at=old_fetched_at,
        )
        snapshot = InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            metrics={
                "reach": {"value": None, "availability": "unavailable"},
                "engagement": {"value": None, "availability": "unavailable"},
                "views": {"value": None, "availability": "unavailable"},
            },
            follower_growth={"availability": "available", "points": []},
            profile_metadata={},
            fetched_at=old_fetched_at,
            sync_state=previous_state,
        )
        slot = InsightsSnapshotSlot.objects.create(
            social_account=self.account,
            duration_days=28,
            published_account_sync_state=previous_state,
            published_content_sync_state=previous_state,
            active_sync_state=self.state,
        )
        old_snapshot_values = (snapshot.metrics.copy(), snapshot.fetched_at)
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
            self.native_metrics_payload(
                period="days_28",
                reach_value=28,
                engagement_value=128,
                views_value=228,
                end_dates=[
                    self.since + timedelta(days=1),
                    self.since + timedelta(days=14),
                    self.until,
                ],
                value_step=1,
            ),
        ]

        self.run_account_task(client)

        snapshot.refresh_from_db()
        self.state.refresh_from_db()
        new_snapshot = InsightsAccountSnapshot.objects.get(sync_state=self.state)
        slot.refresh_from_db()
        self.assertEqual((snapshot.metrics, snapshot.fetched_at), old_snapshot_values)
        self.assertNotEqual(self.state.id, previous_state.id)
        self.assertEqual(new_snapshot.sync_state_id, self.state.id)
        self.assertGreater(new_snapshot.fetched_at, old_fetched_at)
        self.assertEqual(new_snapshot.fetched_at, self.state.account_completed_at)
        self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(slot.published_account_sync_state_id, self.state.id)
        self.assertEqual(slot.active_sync_state_id, self.state.id)
        for name, expected_value, provider_metric in (
            ("reach", 30, "page_total_media_view_unique"),
            ("engagement", 130, "page_post_engagements"),
            ("views", 230, "page_media_view"),
        ):
            self.assertEqual(new_snapshot.metrics[name]["value"], expected_value)
            self.assertEqual(new_snapshot.metrics[name]["availability"], "available")
            self.assertEqual(new_snapshot.metrics[name]["provider_metric"], provider_metric)
            self.assertEqual(new_snapshot.metrics[name]["period"], "days_28")
            self.assertNotIn("aggregation", new_snapshot.metrics[name])
        self.assertEqual(
            InsightsAccountSnapshot.objects.filter(
                social_account=self.account,
                since=self.since,
                until=self.until,
                api_version="v26.0",
                is_deleted=False,
            ).count(),
            2,
        )

    def test_facebook_provider_failure_preserves_existing_snapshot(self):
        old_fetched_at = timezone.now() - timedelta(days=2)
        snapshot = InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            metrics={"reach": {"value": 88, "availability": "available"}},
            follower_growth={"availability": "available", "points": []},
            profile_metadata={"name": "Saved Page"},
            fetched_at=old_fetched_at,
        )
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 125},
            MetaAPIError(
                "Page Insights permission required.",
                status_code=403,
                error_payload={"error": {"code": 200, "message": "Permissions error."}},
            ),
            self.native_metrics_payload(period="week"),
        ]

        result = self.run_account_task(client)

        snapshot.refresh_from_db()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(snapshot.metrics, {"reach": {"value": 88, "availability": "available"}})
        self.assertEqual(snapshot.profile_metadata, {"name": "Saved Page"})
        self.assertEqual(snapshot.fetched_at, old_fetched_at)
        self.assertEqual(
            InsightsAccountSnapshot.objects.filter(
                social_account=self.account,
                since=self.since,
                until=self.until,
                api_version="v26.0",
                is_deleted=False,
            ).count(),
            1,
        )

    def test_missing_metric_is_unavailable_not_fabricated_as_zero(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
            self.native_metrics_payload(period="week", omit={"page_total_media_view_unique"}),
        ]
        result = self.run_account_task(client)
        self.assertEqual(result["status"], "complete")
        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        reach = snapshot.metrics["reach"]
        self.assertIsNone(reach["value"])
        self.assertEqual(reach["availability"], "unavailable")
        self.assertEqual(reach["provider_metric"], "page_total_media_view_unique")
        self.assertEqual(reach["period"], "week")
        self.state.refresh_from_db()
        self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)

    def test_profile_followers_are_not_replaced_by_daily_follows(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
            self.native_metrics_payload(period="week"),
        ]

        self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        self.assertEqual(snapshot.metrics["followers"]["value"], 123)
        self.assertEqual(snapshot.metrics["followers"]["provider_metric"], "followers_count")
        self.assertEqual(snapshot.follower_growth["points"][-1]["value"]["value"], 11)

    def test_missing_profile_followers_stays_unavailable_despite_daily_follows(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1"},
            self.insights_payload(),
            self.native_metrics_payload(period="week"),
        ]

        result = self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        followers = snapshot.metrics["followers"]
        self.assertEqual(result["status"], "complete")
        self.assertIsNone(followers["value"])
        self.assertEqual(followers["availability"], "unavailable")
        self.assertEqual(followers["provider_metric"], "followers_count")
        self.assertEqual(snapshot.follower_growth["points"][-1]["value"]["value"], 11)

    def test_28_day_range_uses_native_days_28_reach_and_preserves_zero(self):
        self.until = self.since + timedelta(days=27)
        self.state.until = self.until
        self.state.save(update_fields=("until", "updated_at"))
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 0},
            self.insights_payload(),
            self.native_metrics_payload(
                period="days_28",
                reach_value=0,
                engagement_value=0,
                views_value=0,
            ),
        ]

        result = self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(snapshot.metrics["followers"]["value"], 0)
        self.assertEqual(snapshot.metrics["engagement"]["value"], 0)
        self.assertEqual(snapshot.metrics["views"]["value"], 0)
        self.assertEqual(snapshot.metrics["reach"]["value"], 0)
        self.assertEqual(snapshot.metrics["reach"]["period"], "days_28")
        self.assertEqual(snapshot.metrics["reach"]["measurement"], "unique_media_viewers")
        self.assertEqual(snapshot.metrics["engagement"]["source"], "facebook")
        self.assertEqual(snapshot.metrics["engagement"]["period"], "days_28")
        self.assertNotIn("aggregation", snapshot.metrics["engagement"])
        self.assertEqual(snapshot.metrics["views"]["period"], "days_28")
        self.assertNotIn("aggregation", snapshot.metrics["views"])
        self.assertEqual(snapshot.metrics["views"]["provider_metric"], "page_media_view")
        client.get.assert_any_call(
            "/facebook-page-1/insights",
            access_token="facebook-page-token",
            params={
                "metric": "page_total_media_view_unique,page_post_engagements,page_media_view",
                "period": "days_28",
                "since": self.since.isoformat(),
                "until": self.until.isoformat(),
            },
        )

    def test_30_day_range_does_not_request_or_fabricate_account_reach(self):
        self.until = self.since + timedelta(days=29)
        self.state.until = self.until
        self.state.save(update_fields=("until", "updated_at"))
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
        ]

        result = self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        reach = snapshot.metrics["reach"]
        self.assertEqual(result["status"], "complete")
        self.assertEqual(client.get.call_count, 2)
        self.assertIsNone(reach["value"])
        self.assertEqual(reach["availability"], "not_supported")
        self.assertEqual(reach["reason"], "no_exact_native_aggregate_for_selected_range")
        self.assertEqual(reach["provider_metric"], "page_total_media_view_unique")
        self.assertEqual(reach["measurement"], "unique_media_viewers")
        self.assertIsNone(reach["period"])

    def test_90_day_range_does_not_request_or_fabricate_account_reach(self):
        self.until = self.since + timedelta(days=89)
        self.state.until = self.until
        self.state.save(update_fields=("until", "updated_at"))
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
        ]

        result = self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(client.get.call_count, 2)
        self.assertIsNone(snapshot.metrics["reach"]["value"])
        self.assertEqual(snapshot.metrics["reach"]["availability"], "not_supported")
        self.assertEqual(
            snapshot.metrics["reach"]["reason"],
            "no_exact_native_aggregate_for_selected_range",
        )
        self.assertEqual(snapshot.metrics["reach"]["provider_metric"], "page_total_media_view_unique")
        self.assertIsNone(snapshot.metrics["reach"]["period"])

    def test_native_metric_unavailable_is_not_fabricated_as_zero(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            self.insights_payload(),
            self.native_metrics_payload(period="week", omit={"page_post_engagements"}),
        ]

        result = self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        engagement = snapshot.metrics["engagement"]
        self.assertEqual(result["status"], "complete")
        self.assertIsNone(engagement["value"])
        self.assertEqual(engagement["availability"], "unavailable")
        self.assertEqual(engagement["reason"], "metric_not_returned")

    def test_permission_error_keeps_facebook_account_stage_partial(self):
        permission_error = MetaAPIError(
            "Page Insights permission required.",
            status_code=403,
            error_payload={"error": {"code": 200, "message": "Permissions error."}},
        )
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            permission_error,
            permission_error,
        ]

        result = self.run_account_task(client)

        self.state.refresh_from_db()
        self.work.refresh_from_db()
        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.state.account_status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.account_error_reason, "read_insights")
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertEqual(snapshot.metrics["engagement"]["availability"], "permission_required")

    def test_exhausted_facebook_account_request_retries_fail_the_stage(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            MetaAPIError(
                "Temporary provider failure.",
                status_code=429,
                error_payload={"error": {"code": 4, "message": "Rate limited."}},
            ),
        ]
        self.work.provider_retry_count = 3
        self.work.save(update_fields=("provider_retry_count", "updated_at"))

        result = self.run_account_task(client)

        self.state.refresh_from_db()
        self.work.refresh_from_db()
        self.assertEqual(result["status"], InsightsSyncStatus.FAILED)
        self.assertEqual(self.state.account_status, InsightsSyncStatus.FAILED)
        self.assertEqual(self.state.account_error_code, "rate_limited")
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.TERMINAL)

    def test_facebook_account_and_content_complete_produce_overall_complete(self):
        from .sync_service import _aggregate_overall_status

        InsightsAccountSnapshot.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            metrics={
                "reach": {
                    "value": None,
                    "availability": "not_supported",
                    "reason": "no_exact_native_aggregate_for_selected_range",
                    "provider_metric": "page_total_media_view_unique",
                    "period": None,
                    "measurement": "unique_media_viewers",
                },
            },
            follower_growth={"availability": "unavailable", "points": []},
            fetched_at=timezone.now(),
        )
        self.state.account_status = InsightsSyncStatus.COMPLETE
        self.state.content_status = InsightsSyncStatus.COMPLETE
        self.state.status = InsightsSyncStatus.SYNCING

        _aggregate_overall_status(self.state)

        self.assertEqual(self.state.status, InsightsSyncStatus.COMPLETE)

    def test_daily_metric_requires_full_inclusive_date_coverage(self):
        self.until = self.since + timedelta(days=29)
        self.state.until = self.until
        self.state.save(update_fields=("until", "updated_at"))
        partial_data = self.insights_payload()
        for metric in partial_data["data"]:
            if metric["name"] == "page_media_view":
                metric["values"].pop()
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            partial_data,
        ]

        self.run_account_task(client)

        snapshot = InsightsAccountSnapshot.objects.get(social_account=self.account)
        views = snapshot.metrics["views"]
        self.assertIsNone(views["value"])
        self.assertEqual(views["availability"], "unavailable")
        self.assertEqual(views["reason"], "incomplete_date_coverage")

    def test_invalid_meta_credential_fails_account_stage_without_provider_call(self):
        from .tasks import sync_account_insights_task

        client = SimpleNamespace(get=Mock())
        with (
            patch(
                "apps.insights.sync_service.MetaCredentialService.get_access_token",
                side_effect=MetaIntegrationError("credential unavailable"),
            ),
            patch("apps.insights.sync_service.MetaAPIClient", return_value=client),
        ):
            result = sync_account_insights_task.run(work_id=str(self.work.id), generation=1)
        self.assertEqual(result["status"], "failed")
        client.get.assert_not_called()
        self.state.refresh_from_db()
        self.work.refresh_from_db()
        self.assertEqual(self.state.account_status, InsightsSyncStatus.FAILED)
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertFalse(InsightsAccountSnapshot.objects.exists())

    def test_rate_limit_rearms_only_account_work_for_existing_retry_flow(self):
        client = SimpleNamespace(get=Mock())
        client.get.side_effect = [
            {"id": "facebook-page-1", "followers_count": 123},
            MetaAPIError("rate limited", status_code=429, error_payload={"error": {"code": 4}}),
        ]
        result = self.run_account_task(client)
        self.assertEqual(result["status"], "retrying")
        self.work.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.work.provider_retry_count, 1)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertFalse(InsightsAccountSnapshot.objects.exists())

    def test_facebook_content_work_can_be_dispatched_and_claimed(self):
        from .sync_service import claim_stage_work, dispatch_stage_work
        from .tasks import sync_instagram_content_batch_task

        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-content-task"),
        ) as dispatch:
            self.assertTrue(dispatch_stage_work(self.content_work.id))
        dispatch.assert_called_once_with(
            kwargs={
                "work_id": str(self.content_work.id),
                "generation": 1,
                "sync_state_id": str(self.state.id),
                "stage": "content",
                "dispatched_at": ANY,
                "dispatch_attempt": 1,
                "batch_number": ANY,
                "handoff_count": ANY,
            },
            task_id=ANY,
        )
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)
        claim = claim_stage_work(work_id=self.content_work.id, generation=1)
        self.assertEqual(claim["stage"], InsightsSyncWorkStage.CONTENT)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)

    def test_facebook_account_stage_dispatch_uses_existing_account_task(self):
        from .sync_service import dispatch_stage_work
        from .tasks import sync_account_insights_task, sync_instagram_content_batch_task

        self.work.status = InsightsSyncWorkStatus.PENDING
        self.work.save(update_fields=("status", "updated_at"))
        self.content_work.status = InsightsSyncWorkStatus.PENDING
        self.content_work.save(update_fields=("status", "updated_at"))
        with (
            patch.object(sync_account_insights_task, "apply_async", return_value=SimpleNamespace(id="account-task")) as account_dispatch,
            patch.object(sync_instagram_content_batch_task, "apply_async") as content_dispatch,
        ):
            self.assertTrue(dispatch_stage_work(self.work.id))

        account_dispatch.assert_called_once_with(
            kwargs={
                "work_id": str(self.work.id),
                "generation": 1,
                "sync_state_id": str(self.state.id),
                "stage": "account",
                "dispatched_at": ANY,
                "dispatch_attempt": 1,
                "batch_number": None,
                "handoff_count": ANY,
            },
            task_id=ANY,
        )
        content_dispatch.assert_not_called()
        self.work.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.work.status, InsightsSyncWorkStatus.DISPATCHED)
        self.assertEqual(self.work.celery_task_id, "account-task")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)


class FacebookContentSyncTests(TransactionTestCase):
    since = date(2026, 9, 1)
    until = date(2026, 9, 30)

    def setUp(self):
        self.owner = User.objects.create_user(
            email="facebook-content-sync@example.com",
            first_name="Facebook Content",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-FB-CONTENT-SYNC",
            name="Facebook Content Org",
            slug="facebook-content-sync-org",
            industry="Retail",
            created_by=self.owner,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.FACEBOOK,
            platform_account_id="facebook-page-content-1",
            username="facebook-content-page",
            status=SocialAccountStatus.CONNECTED,
            is_valid=True,
        )
        self.state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            status=InsightsSyncStatus.SYNCING,
            account_status=InsightsSyncStatus.COMPLETE,
            content_status=InsightsSyncStatus.QUEUED,
        )
        self.content_work = InsightsSyncWork.objects.create(
            sync_state=self.state,
            stage=InsightsSyncWorkStage.CONTENT,
            generation=1,
            status=InsightsSyncWorkStatus.DISPATCHED,
        )
        self.client = SimpleNamespace(get=Mock())
        self.post_insights_response = self.complete_post_insights()
        self._facebook_page_responses = None
        self._facebook_router_initialized = False

    @staticmethod
    def post(post_id="post-1", **overrides):
        item = {
            "id": post_id,
            "message": "A Facebook post",
            "created_time": "2026-09-15T13:24:00+0000",
            "permalink_url": f"https://facebook.example.test/{post_id}",
            "shares": {"count": 2},
            "comments": {"data": [], "summary": {"total_count": 3}},
            "reactions": {"data": [], "summary": {"total_count": 4}},
        }
        item.update(overrides)
        return item

    @staticmethod
    def complete_post_insights():
        return {"data": [
            {"name": "post_total_media_view_unique", "period": "lifetime", "values": [{"value": 12}]},
            {"name": "post_media_view", "period": "lifetime", "values": [{"value": 21}]},
            {"name": "post_clicks", "period": "lifetime", "values": [{"value": 6}]},
        ]}

    @staticmethod
    def page(posts, *, after=None, has_next=False):
        paging = {}
        if has_next:
            paging["next"] = "present"
            paging["cursors"] = {"after": after} if after else {}
        return {"data": posts, "paging": paging}

    def run_content_task(self, *, generation=None):
        from .tasks import sync_instagram_content_batch_task

        request_mock = self.client.get
        if not self._facebook_router_initialized:
            configured = request_mock.side_effect
            if isinstance(configured, (list, tuple)):
                self._facebook_page_responses = iter(configured)
            else:
                self._facebook_page_responses = configured
            self._facebook_page_return_value = request_mock.return_value
            self._facebook_router_initialized = True

        def route_request(path, **kwargs):
            if path.endswith("/insights"):
                result = self.post_insights_response
                if isinstance(result, BaseException):
                    raise result
                if callable(result):
                    return result(path, **kwargs)
                return result

            page_responses = self._facebook_page_responses
            if isinstance(page_responses, BaseException):
                raise page_responses
            if callable(page_responses):
                return page_responses(path, **kwargs)
            if page_responses is not None:
                return next(page_responses)
            return self._facebook_page_return_value

        request_mock.side_effect = route_request

        with (
            patch(
                "apps.insights.sync_service.MetaCredentialService.get_access_token",
                return_value="facebook-page-token",
            ) as token_resolver,
            patch("apps.insights.sync_service.MetaAPIClient", return_value=self.client),
        ):
            result = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation if generation is None else generation,
            )
        self.token_resolver = token_resolver
        return result

    def test_content_sync_fetches_and_persists_available_facebook_post_fields(self):
        self.client.get.return_value = self.page([self.post()])
        self.post_insights_response = {"data": [
            {"name": "post_total_media_view_unique", "period": "lifetime", "values": [{"value": 12}]},
            {"name": "post_media_view", "period": "lifetime", "values": [{"value": 21}]},
            {"name": "post_clicks", "period": "lifetime", "values": [{"value": 6}]},
        ]}
        result = self.run_content_task()

        self.assertEqual(result["content_status"], InsightsSyncStatus.COMPLETE)
        self.token_resolver.assert_called_once_with(social_account=self.account)
        self.assertEqual(self.client.get.call_args_list[0], call(
            "/facebook-page-content-1/posts",
            access_token="facebook-page-token",
            params={
                "fields": (
                    "id,message,created_time,permalink_url,shares,"
                    "comments.limit(0).summary(true),reactions.limit(0).summary(true)"
                ),
                "limit": 25,
            },
        ))
        self.assertEqual(self.client.get.call_args_list[1], call(
            "/post-1/insights",
            access_token="facebook-page-token",
            params={
                "metric": (
                    "post_total_media_view_unique,post_media_view,post_clicks"
                ),
                "period": "lifetime",
            },
        ))
        snapshot = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="post-1",
        )
        self.assertEqual(snapshot.caption, "A Facebook post")
        self.assertEqual(snapshot.permalink, "https://facebook.example.test/post-1")
        self.assertEqual(snapshot.published_at.date(), date(2026, 9, 15))
        self.assertEqual(snapshot.api_version, "v26.0")
        self.assertIsNotNone(snapshot.fetched_at)
        self.assertEqual(snapshot.metrics["shares"]["value"], 2)
        self.assertEqual(snapshot.metrics["comments"]["value"], 3)
        self.assertEqual(snapshot.metrics["reactions"]["value"], 4)
        self.assertEqual(snapshot.metrics["reactions"]["source"], "facebook")
        self.assertEqual(snapshot.metrics["reach"]["value"], 12)
        self.assertEqual(snapshot.metrics["reach"]["provider_metric"], "post_total_media_view_unique")
        self.assertEqual(snapshot.metrics["reach"]["measurement"], "unique_media_viewers")
        self.assertEqual(snapshot.metrics["reach"]["period"], "lifetime")
        self.assertEqual(snapshot.metrics["views"]["value"], 21)
        self.assertIsNone(snapshot.metrics["reactions_by_type"]["value"])
        self.assertEqual(snapshot.metrics["reactions_by_type"]["availability"], "unavailable")
        self.assertEqual(snapshot.metrics["reactions_by_type"]["reason"], "metric_not_returned")
        self.assertEqual(snapshot.metrics["clicks"]["value"], 6)
        self.assertIsNone(snapshot.metrics["clicks_by_type"]["value"])
        self.assertEqual(snapshot.metrics["clicks_by_type"]["availability"], "unavailable")
        self.assertEqual(snapshot.metrics["clicks_by_type"]["reason"], "metric_not_returned")
        self.assertIn("engagement", snapshot.metrics)
        self.assertIsNone(snapshot.metrics["engagement"]["value"])
        self.assertEqual(snapshot.metrics["engagement"]["availability"], "unavailable")
        requested_metrics = self.client.get.call_args_list[1].kwargs["params"]["metric"]
        self.assertNotIn("post_reactions_by_type_total", requested_metrics)
        self.assertNotIn("post_clicks_by_type", requested_metrics)
        self.assertNotIn("page_impressions_unique", str(self.client.get.call_args))
        self.assertNotIn("page_impressions", str(self.client.get.call_args))
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.status, InsightsSyncStatus.COMPLETE)
        self.assertEqual((self.state.items_discovered, self.state.items_processed, self.state.items_total), (1, 1, 1))
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)

    def test_missing_shares_does_not_make_complete_facebook_sync_partial(self):
        post_without_shares = self.post("post-without-shares")
        post_without_shares.pop("shares")
        self.client.get.return_value = self.page([post_without_shares])
        self.post_insights_response = self.complete_post_insights()

        result = self.run_content_task()

        self.assertEqual(result["content_status"], InsightsSyncStatus.COMPLETE)
        snapshot = InsightsMediaSnapshot.objects.get(provider_media_id="post-without-shares")
        self.assertIsNone(snapshot.metrics["shares"]["value"])
        self.assertEqual(snapshot.metrics["shares"]["availability"], "unavailable")
        self.assertEqual(snapshot.metrics["shares"]["reason"], "metric_not_returned")
        self.assertIsNone(snapshot.metrics["engagement"]["value"])
        self.assertEqual(snapshot.metrics["engagement"]["availability"], "unavailable")
        self.state.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.error_code, "")

    def test_missing_post_metrics_remain_unavailable_instead_of_zero(self):
        self.post_insights_response = {"data": []}
        self.client.get.return_value = self.page([{
            "id": "post-without-counts",
            "created_time": "2026-09-15T13:24:00+0000",
        }])
        self.run_content_task()
        snapshot = InsightsMediaSnapshot.objects.get(provider_media_id="post-without-counts")
        for metric in ("likes", "comments", "shares", "reactions", "reach", "views", "engagement"):
            with self.subTest(metric=metric):
                self.assertIsNone(snapshot.metrics[metric]["value"])
                self.assertEqual(snapshot.metrics[metric]["availability"], "unavailable")

    def test_metadata_and_insights_updates_merge_without_erasing_other_metrics(self):
        from .sync_service import _persist_facebook_posts, _store_media_metrics

        snapshot = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="post-merge",
            api_version="v26.0",
            metrics={
                "reactions": {"value": 8, "availability": "available", "source": "facebook"},
                "comments": {"value": 2, "availability": "available", "source": "facebook"},
                "shares": {"value": 1, "availability": "available", "source": "facebook"},
                "reach": {"value": 50, "availability": "available", "source": "facebook"},
            },
            fetched_at=timezone.now(),
        )
        metadata_post = self.post(
            "post-merge",
            shares=None,
            comments=None,
            reactions=None,
            message="Updated metadata",
        )
        _persist_facebook_posts(
            account=self.account,
            page=self.page([metadata_post]),
            since=self.since,
            until=self.until,
            api_version="v26.0",
        )
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.caption, "Updated metadata")
        self.assertEqual(snapshot.metrics["reactions"]["value"], 8)
        self.assertEqual(snapshot.metrics["comments"]["value"], 2)
        self.assertEqual(snapshot.metrics["shares"]["value"], 1)
        self.assertEqual(snapshot.metrics["reach"]["value"], 50)

        _store_media_metrics(
            account=self.account,
            media_id="post-merge",
            metrics={
                "reach": {"value": None, "availability": "unavailable", "reason": "metric_not_returned"},
                "views": {"value": 100, "availability": "available"},
                "clicks": {"value": 4, "availability": "available"},
            },
            preserve_available=True,
        )
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.metrics["reach"]["value"], 50)
        self.assertEqual(snapshot.metrics["views"]["value"], 100)
        self.assertEqual(snapshot.metrics["clicks"]["value"], 4)
        self.assertEqual(snapshot.metrics["reactions"]["value"], 8)
        self.assertEqual(snapshot.metrics["comments"]["value"], 2)
        self.assertEqual(snapshot.metrics["shares"]["value"], 1)

    def test_created_time_filter_is_inclusive_at_both_boundaries(self):
        self.client.get.return_value = self.page([
            self.post("at-since", created_time="2026-09-01T00:00:00+0000"),
            self.post("before-since", created_time="2026-08-31T23:59:59+0000"),
            self.post("at-until", created_time="2026-09-30T23:59:59+0000"),
            self.post("after-until", created_time="2026-10-01T00:00:00+0000"),
        ])
        self.run_content_task()
        self.assertEqual(
            set(InsightsMediaSnapshot.objects.filter(social_account=self.account).values_list("provider_media_id", flat=True)),
            {"at-since", "at-until"},
        )
        self.state.refresh_from_db()
        self.assertEqual((self.state.items_discovered, self.state.items_processed), (2, 2))

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=2)
    def test_facebook_cursor_is_checkpointed_and_resumed_until_complete(self):
        from .tasks import sync_instagram_content_batch_task

        self.client.get.side_effect = [
            self.page([self.post("first-page")], after="page-two-cursor", has_next=True),
            self.page([self.post("second-page")]),
        ]
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-content-continuation"),
        ) as continuation_dispatch:
            first = self.run_content_task()
            self.state.refresh_from_db()
            self.content_work.refresh_from_db()
            self.assertTrue(first["continue"])
            self.assertEqual(self.state.checkpoint["pages_fetched"], 1)
            self.assertEqual(self.state.checkpoint["max_pages"], 2)
            self.assertEqual(self.state.checkpoint["next_cursor"], "page-two-cursor")
            self.assertEqual(self.state.provider_cursor, "page-two-cursor")
            self.assertIsNone(self.state.items_total)
            continuation_dispatch.assert_called_once()
            second = self.run_content_task()

        self.assertEqual(second["content_status"], InsightsSyncStatus.COMPLETE)
        post_calls = [item for item in self.client.get.call_args_list if item.args[0].endswith("/posts")]
        self.assertEqual(post_calls[1].kwargs["params"]["after"], "page-two-cursor")
        self.assertEqual(InsightsMediaSnapshot.objects.filter(social_account=self.account).count(), 2)
        self.state.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_total, 2)
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(self.state.checkpoint, {})

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    def test_page_ceiling_rearms_and_budget_exhaustion_keeps_more_content_evidence(self):
        from .tasks import sync_instagram_content_batch_task

        self.client.get.side_effect = [
            self.page([self.post("first-page")], after="page-two-cursor", has_next=True),
            self.page([self.post("second-page")], after="page-three-cursor", has_next=True),
        ]
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-content-continuation"),
        ) as continuation_dispatch:
            first = self.run_content_task()
            self.state.refresh_from_db()
            self.assertTrue(first["continue"])
            self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
            self.assertEqual(self.state.checkpoint["pages_fetched"], 0)
            self.assertEqual(self.state.provider_cursor, "page-two-cursor")
            second = self.run_content_task()

        self.assertEqual(second["content_status"], InsightsSyncStatus.PARTIAL)
        continuation_dispatch.assert_called_once()
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.checkpoint["stop_reason"], "automatic_continuation_budget_reached")
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
        self.assertTrue(self.state.checkpoint["has_more"])
        self.assertEqual(self.state.checkpoint["next_cursor"], "page-three-cursor")
        self.assertEqual(self.state.provider_cursor, "page-three-cursor")
        self.assertEqual((self.state.items_discovered, self.state.items_processed, self.state.items_total), (2, 2, 2))
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        from .snapshot_read import _attempt_payload

        attempt_payload = _attempt_payload(self.state)
        self.assertTrue(attempt_payload["more_content_available"])
        self.assertNotIn("provider_cursor", attempt_payload)
        self.assertNotIn("checkpoint", attempt_payload)
        self.assertNotIn("page-three-cursor", str(attempt_payload))

    def test_duplicate_post_across_pages_updates_one_snapshot_and_counts_once(self):
        from .tasks import sync_instagram_content_batch_task

        self.client.get.side_effect = [
            self.page([self.post("repeated-post")], after="cursor-2", has_next=True),
            self.page([
                self.post("repeated-post", message="Updated post text"),
                self.post("new-post"),
            ]),
        ]
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-content-continuation"),
        ):
            self.run_content_task()
            self.run_content_task()
        self.assertEqual(InsightsMediaSnapshot.objects.filter(social_account=self.account).count(), 2)
        self.assertEqual(InsightsContentSnapshotItem.objects.filter(sync_state=self.state).count(), 2)
        repeated = InsightsMediaSnapshot.objects.get(provider_media_id="repeated-post")
        self.assertEqual(repeated.caption, "Updated post text")
        repeated_version = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="repeated-post",
        )
        self.assertEqual(repeated_version.caption, "Updated post text")
        self.assertEqual(repeated_version.metrics["reach"]["value"], 12)
        self.state.refresh_from_db()
        self.assertEqual((self.state.items_discovered, self.state.items_processed, self.state.items_total), (2, 2, 2))

    def test_explicit_refresh_after_partial_creates_new_facebook_attempt(self):
        from .sync_service import request_insights_sync

        self.state.status = InsightsSyncStatus.PARTIAL
        self.state.content_status = InsightsSyncStatus.PARTIAL
        self.state.provider_cursor = "retry-from-this-cursor"
        self.state.checkpoint = {
            "next_cursor": "retry-from-this-cursor",
            "has_more": True,
            "pages_fetched": 1,
            "max_pages": 1,
            "automatic_continuations": 1,
            "stop_reason": "automatic_continuation_budget_reached",
            "discovered_post_ids": ["already-seen"],
        }
        self.state.items_discovered = 1
        self.state.items_processed = 1
        self.state.items_total = 1
        self.state.save()
        self.content_work.status = InsightsSyncWorkStatus.TERMINAL
        self.content_work.save(update_fields=("status", "updated_at"))

        with patch("apps.insights.sync_service._dispatch_sync_tasks") as dispatch:
            with transaction.atomic():
                request_insights_sync(
                    social_account_id=self.account.id,
                    since=self.since,
                    until=self.until,
                )
                dispatch.assert_not_called()
            # TransactionTestCase commits the outer transaction normally, so
            # on_commit must dispatch only after this boundary is crossed.
        dispatch.assert_called_once()
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        new_state = InsightsSyncState.objects.exclude(id=self.state.id).get()
        self.assertEqual(self.state.provider_cursor, "retry-from-this-cursor")
        self.assertEqual(self.state.checkpoint["next_cursor"], "retry-from-this-cursor")
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
        self.assertEqual(self.state.checkpoint["pages_fetched"], 1)
        self.assertEqual(self.state.status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.checkpoint["discovered_post_ids"], ["already-seen"])
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertEqual(new_state.status, InsightsSyncStatus.QUEUED)
        self.assertEqual(new_state.checkpoint, {})
        self.assertEqual(new_state.provider_cursor, "")
        self.assertEqual(new_state.items_processed, 0)

    def test_invalid_facebook_credential_fails_without_provider_call(self):
        from .tasks import sync_instagram_content_batch_task

        with (
            patch(
                "apps.insights.sync_service.MetaCredentialService.get_access_token",
                side_effect=MetaIntegrationError("credential unavailable"),
            ),
            patch("apps.insights.sync_service.MetaAPIClient", return_value=self.client),
        ):
            result = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=1,
            )
        self.assertEqual(result["status"], "failed")
        self.client.get.assert_not_called()
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.FAILED)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertFalse(InsightsMediaSnapshot.objects.exists())

    def test_permission_error_is_terminal_partial_without_raw_provider_details(self):
        self.client.get.return_value = self.page([self.post()])
        self.post_insights_response = MetaAPIError(
            "Raw private permission detail",
            status_code=403,
            error_payload={
                "error": {
                    "code": 200,
                    "error_subcode": 10,
                    "type": "OAuthException",
                    "message": (
                        "Permissions error access_token=DIAG_ACCESS_SECRET "
                        "Bearer DIAG_BEARER_SECRET "
                        "https://meta.example/posts?access_token=DIAG_URL_SECRET "
                        "12345678901234"
                    ),
                    "fbtrace_id": "TRACE_ABC123",
                    "private_payload_field": "DIAG_RAW_PAYLOAD_SECRET",
                },
            },
        )
        result = self.run_content_task()

        self.assertEqual(result["status"], InsightsSyncStatus.PARTIAL)
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        snapshot = InsightsMediaSnapshot.objects.get(provider_media_id="post-1")
        self.assertEqual(self.state.error_code, "permission_required")
        self.assertEqual(self.state.error_reason, "read_insights")
        self.assertEqual(self.state.content_status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        for metric in ("reach", "views", "reactions_by_type", "clicks", "clicks_by_type"):
            self.assertEqual(snapshot.metrics[metric]["availability"], "permission_required")
            self.assertIsNone(snapshot.metrics[metric]["value"])

    def test_rate_limited_post_exhaustion_records_one_post_and_continues(self):
        from .tasks import sync_instagram_content_batch_task

        self.client.get.return_value = self.page([self.post("retry-post"), self.post("next-post")])
        self.post_insights_response = MetaAPIError(
            "Temporary provider failure",
            status_code=429,
            error_payload={"error": {"code": 4, "message": "Rate limited"}},
        )
        self.content_work.provider_retry_count = 3
        self.content_work.save(update_fields=("provider_retry_count", "updated_at"))

        with patch("apps.insights.tasks.dispatch_stage_work") as dispatch:
            result = self.run_content_task()

        self.assertEqual(result["status"], InsightsSyncStatus.SYNCING)
        self.assertTrue(result["continue"])
        dispatch.assert_called_once_with(str(self.content_work.id))
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 2)
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(self.state.checkpoint["offset"], 1)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.error_code, "rate_limited")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.provider_retry_count, 0)
        first = InsightsMediaSnapshot.objects.get(provider_media_id="retry-post")
        self.assertEqual(first.metrics["reach"]["availability"], "provider_error")
        self.assertEqual(first.metrics["reach"]["reason"], "rate_limited")
        second = InsightsMediaSnapshot.objects.get(provider_media_id="next-post")
        self.assertEqual(second.metrics["reach"]["availability"], "unavailable")

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=4,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_multiple_facebook_failures_recover_without_skipping_posts(self):
        self.client.get.return_value = self.page([
            self.post(f"post-{number}") for number in range(5)
        ])
        fourth_request_started = threading.Event()
        call_counts = {}
        calls_lock = threading.Lock()

        def provider_response(path, **_kwargs):
            media_id = path.strip("/").split("/")[0]
            with calls_lock:
                call_counts[media_id] = call_counts.get(media_id, 0) + 1
                attempt = call_counts[media_id]
            if media_id == "post-1" and attempt == 1:
                if not fourth_request_started.wait(timeout=5):
                    raise AssertionError("later in-flight request did not start")
                raise MetaAPIError("temporary failure", status_code=503)
            if media_id == "post-3" and attempt == 1:
                fourth_request_started.set()
                raise MetaAPIError("temporary failure", status_code=503)
            return self.complete_post_insights()

        self.post_insights_response = provider_response

        first = self.run_content_task()
        self.assertEqual(first["status"], "retrying")
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.checkpoint["offset"], 1)
        self.assertEqual(self.state.checkpoint["completed_offsets"], [2])
        self.assertEqual(self.state.items_processed, 2)
        self.assertEqual(self.content_work.provider_retry_count, 1)

        # Retry handling persisted a future next_attempt_at and returned the
        # work to PENDING. Simulate the retry becoming due, then use the normal
        # reconciler/dispatcher transition before executing the next task.
        from .sync_service import reconcile_insights_sync_work
        from .tasks import sync_instagram_content_batch_task

        self.content_work.next_attempt_at = timezone.now() - timedelta(seconds=1)
        self.content_work.save(update_fields=("next_attempt_at", "updated_at"))
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-content-retry"),
        ) as retry_dispatch:
            reconciliation = reconcile_insights_sync_work()
            self.assertEqual(reconciliation["published"], 1)
            retry_dispatch.assert_called_once()
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)

        second = self.run_content_task()

        self.assertEqual(second["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(call_counts, {
            "post-0": 1,
            "post-1": 2,
            "post-2": 1,
            "post-3": 2,
            "post-4": 1,
        })
        post_page_calls = [
            call_item for call_item in self.client.get.call_args_list
            if call_item.args[0].endswith("/posts")
        ]
        self.assertEqual(len(post_page_calls), 1)
        self.assertEqual(
            set(InsightsMediaSnapshot.objects.filter(
                social_account=self.account,
            ).values_list("provider_media_id", flat=True)),
            {f"post-{number}" for number in range(5)},
        )
        self.state.refresh_from_db()
        self.assertEqual(self.state.items_processed, 5)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.checkpoint, {})

    def test_transient_post_error_keeps_checkpoint_and_retries_durably(self):
        self.client.get.return_value = self.page([self.post("transient-post")])
        self.post_insights_response = MetaAPIError(
            "Temporary provider failure",
            status_code=503,
            error_payload={"error": {"code": 1, "message": "Temporary failure"}},
        )

        result = self.run_content_task()

        self.assertEqual(result["status"], "retrying")
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 1)
        self.assertEqual(self.state.items_processed, 0)
        self.assertEqual(self.state.checkpoint["offset"], 0)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.provider_retry_count, 1)
        snapshot = InsightsMediaSnapshot.objects.get(provider_media_id="transient-post")
        self.assertEqual(snapshot.metrics["reach"]["availability"], "unavailable")
        self.assertEqual(snapshot.metrics["reach"]["reason"], "metric_not_fetched")

    def test_post_insights_batch_continues_from_checkpoint_without_refetching_page(self):
        from .tasks import sync_instagram_content_batch_task

        self.client.get.return_value = self.page([
            self.post(f"post-{number}") for number in range(6)
        ])
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="facebook-post-insights-continuation"),
        ) as continuation_dispatch:
            first = self.run_content_task()
            self.state.refresh_from_db()
            self.assertTrue(first["continue"])
            self.assertEqual(self.state.items_processed, 5)
            self.assertEqual(self.state.checkpoint["offset"], 5)
            continuation_dispatch.assert_called_once()
            self.content_work.refresh_from_db()
            second = self.run_content_task()

        self.assertEqual(second["content_status"], InsightsSyncStatus.COMPLETE)
        post_page_requests = [
            request for request in self.client.get.call_args_list
            if request.args[0].endswith("/posts")
        ]
        self.assertEqual(len(post_page_requests), 1)
        self.state.refresh_from_db()
        self.assertEqual(self.state.items_processed, 6)
        self.assertEqual(self.state.items_discovered, 6)
        self.assertEqual(InsightsMediaSnapshot.objects.filter(social_account=self.account).count(), 6)
    def test_unsupported_posts_fields_finish_partial_without_persisting_raw_error(self):
        self.client.get.side_effect = MetaAPIError(
            "Raw unsupported field detail",
            status_code=400,
            error_payload={"error": {"code": 100, "message": "Unsupported fields requested."}},
        )
        result = self.run_content_task()
        self.assertEqual(result["status"], InsightsSyncStatus.PARTIAL)
        self.state.refresh_from_db()
        self.assertEqual(self.state.error_code, "not_supported")
        self.assertEqual(self.state.error_reason, "not_supported")
        self.assertNotIn("Raw unsupported", self.state.error_reason)
        self.assertFalse(InsightsMediaSnapshot.objects.exists())

    def test_retryable_provider_error_uses_durable_retry_and_keeps_cursor(self):
        self.state.provider_cursor = "retry-cursor"
        self.state.checkpoint = {"next_cursor": "retry-cursor", "has_more": True}
        self.state.save(update_fields=("provider_cursor", "checkpoint", "updated_at"))
        self.client.get.side_effect = MetaAPIError(
            "Temporary provider failure",
            status_code=429,
            error_payload={"error": {"code": 4}},
        )
        result = self.run_content_task()
        self.assertEqual(result["status"], "retrying")
        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.provider_retry_count, 1)
        self.assertEqual(self.state.provider_cursor, "retry-cursor")
        self.assertEqual(self.state.checkpoint["next_cursor"], "retry-cursor")
        self.assertFalse(InsightsMediaSnapshot.objects.exists())

    def test_stale_generation_cannot_persist_facebook_posts(self):
        from .sync_service import StaleInsightsWorkClaim, claim_stage_work, process_content_sync_batch

        claim = claim_stage_work(work_id=self.content_work.id, generation=1)
        self.assertIsNotNone(claim)
        InsightsSyncWork.objects.filter(id=self.content_work.id).update(generation=2)
        self.client.get.return_value = self.page([self.post()])

        with (
            patch("apps.insights.sync_service.MetaCredentialService.get_access_token", return_value="facebook-page-token"),
            patch("apps.insights.sync_service.MetaAPIClient", return_value=self.client),
            self.assertRaises(StaleInsightsWorkClaim),
        ):
            process_content_sync_batch(claim=claim)
        self.client.get.assert_not_called()
        self.assertFalse(InsightsMediaSnapshot.objects.exists())
        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 0)

    def test_missing_after_cursor_with_next_page_finishes_partial_safely(self):
        self.client.get.return_value = self.page([self.post()], has_next=True)
        result = self.run_content_task()
        self.assertEqual(result["content_status"], InsightsSyncStatus.PARTIAL)
        self.state.refresh_from_db()
        self.assertEqual(self.state.error_code, "pagination_unavailable")
        self.assertEqual(self.state.error_reason, "provider_pagination_cursor_unavailable")
        self.assertTrue(self.state.checkpoint["has_more"])
        self.assertEqual(self.state.checkpoint["next_cursor"], "")
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 1)


class _InsightsSyncWorkflowTestFixtures:
    since = date(2026, 8, 27)
    until = date(2026, 9, 25)

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            email="insights-sync-owner@example.com",
            first_name="Sync Owner",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-INS-SYNC",
            name="Insights Sync Org",
            slug="insights-sync-org",
            industry="Retail",
            created_by=self.owner,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.INSTAGRAM,
            platform_account_id="ig-sync-1",
            username="ig-sync-1",
            status=SocialAccountStatus.CONNECTED,
            is_valid=True,
        )
        self.state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            account_status=InsightsSyncStatus.COMPLETE,
        )
        InsightsSyncWork.objects.create(
            sync_state=self.state,
            stage=InsightsSyncWorkStage.ACCOUNT,
            status=InsightsSyncWorkStatus.TERMINAL,
        )
        self.content_work = InsightsSyncWork.objects.create(
            sync_state=self.state,
            stage=InsightsSyncWorkStage.CONTENT,
            status=InsightsSyncWorkStatus.PENDING,
            next_attempt_at=timezone.now(),
        )
        self.credential_patches = [
            patch(
                "apps.insights.sync_service.get_active_instagram_credential",
                return_value=SimpleNamespace(encrypted_access_token="encrypted-test-value"),
            ),
            patch("apps.insights.sync_service.decrypt_token", return_value="mock-token"),
            patch("apps.insights.sync_service.InstagramAPIClient"),
        ]
        for mocked in self.credential_patches:
            mocked.start()
            self.addCleanup(mocked.stop)

    @staticmethod
    def media_page(media_ids, *, next_cursor=""):
        data = [
            {
                "id": media_id,
                "media_type": "IMAGE",
                "timestamp": "2026-09-10T12:00:00+0000",
                "like_count": 1,
                "comments_count": 0,
            }
            for media_id in media_ids
        ]
        paging = {"cursors": {"after": next_cursor}} if next_cursor else {}
        if next_cursor:
            paging["next"] = "present"
        return {"data": data, "paging": paging}

    @staticmethod
    def metrics_response(*, reach=1, include_engagement=True):
        data = [
            {"name": "reach", "values": [{"value": reach}]},
            {"name": "views", "values": [{"value": 1}]},
            {"name": "shares", "values": [{"value": 0}]},
            {"name": "saved", "values": [{"value": 0}]},
        ]
        if include_engagement:
            data.append({"name": "total_interactions", "values": [{"value": 1}]})
        return {"data": data}

    def _process_content_batch(self):
        from .sync_service import claim_stage_work, process_content_sync_batch

        self.content_work.refresh_from_db()
        if self.content_work.status in {
            InsightsSyncWorkStatus.PENDING,
            InsightsSyncWorkStatus.DISPATCHED,
        }:
            InsightsSyncWork.objects.filter(id=self.content_work.id).update(
                status=InsightsSyncWorkStatus.PUBLISHING,
                next_attempt_at=timezone.now(),
            )
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        if claim is None:
            return {"status": "not_claimed"}
        return process_content_sync_batch(claim=claim)


class InsightsSyncWorkflowTests(_InsightsSyncWorkflowTestFixtures, TransactionTestCase):

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_instagram_page_crossing_since_stops_and_finalizes_in_range_items(self, graph_get):
        page = self.media_page(
            ["in-range-media", "older-media"],
            next_cursor="older-page-cursor",
        )
        page["data"][1]["timestamp"] = "2026-08-26T12:00:00+0000"
        graph_get.side_effect = [page, self.metrics_response()]

        result = self._process_content_batch()

        self.state.refresh_from_db()
        # self.assertEqual(result["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(result["status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_discovered, 1)
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(self.state.items_total, 1)
        self.assertEqual(self.state.error_code, "")
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.provider_cursor, "")
        page_calls = [
            call for call in graph_get.call_args_list
            if call.args[1].endswith("/media")
        ]
        self.assertEqual(len(page_calls), 1)
        self.assertEqual(
            list(InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state, is_deleted=False,
            ).values_list("provider_media_id", flat=True)),
            ["in-range-media"],
        )
        self.assertEqual(
            list(InsightsMediaSnapshot.objects.filter(
                social_account=self.account, is_deleted=False,
            ).values_list("provider_media_id", flat=True)),
            ["in-range-media"],
        )

    def test_instagram_pinned_old_first_item_does_not_stop_pagination(self):
        from .sync_service import _persist_media_page

        page = self.media_page(
            ["pinned-old-media", "in-range-media", "newer-in-range-media"],
            next_cursor="next-page-cursor",
        )
        page["data"][0]["timestamp"] = "2020-01-01T12:00:00+0000"

        eligible, next_cursor, has_more = _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )

        self.assertEqual(eligible, ["in-range-media", "newer-in-range-media"])
        self.assertEqual(next_cursor, "next-page-cursor")
        self.assertTrue(has_more)
        self.assertEqual(
            list(InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state, is_deleted=False,
            ).values_list("provider_media_id", flat=True)),
            ["in-range-media", "newer-in-range-media"],
        )
        self.assertEqual(
            list(InsightsMediaSnapshot.objects.filter(
                social_account=self.account, is_deleted=False,
            ).values_list("provider_media_id", flat=True)),
            ["in-range-media", "newer-in-range-media"],
        )

    def test_instagram_page_newer_than_until_keeps_pagination(self):
        from .sync_service import _persist_media_page

        page = self.media_page(["future-media"], next_cursor="future-page-cursor")
        page["data"][0]["timestamp"] = "2026-09-26T12:00:00+0000"

        eligible, next_cursor, has_more = _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )

        self.assertEqual(eligible, [])
        self.assertEqual(next_cursor, "future-page-cursor")
        self.assertTrue(has_more)
        self.assertFalse(InsightsContentSnapshotItem.objects.exists())
        self.assertFalse(InsightsMediaSnapshot.objects.exists())

    def test_instagram_page_without_since_keeps_pagination(self):
        from .sync_service import _persist_media_page

        page = self.media_page(["old-media"], next_cursor="next-page-cursor")
        page["data"][0]["timestamp"] = "2020-01-01T12:00:00+0000"

        eligible, next_cursor, has_more = _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=None,
            until=None,
        )

        self.assertEqual(eligible, ["old-media"])
        self.assertEqual(next_cursor, "next-page-cursor")
        self.assertTrue(has_more)
        self.assertTrue(InsightsContentSnapshotItem.objects.filter(
            sync_state=self.state, provider_media_id="old-media", is_deleted=False,
        ).exists())

    def test_instagram_item_without_timestamp_does_not_stop_pagination(self):
        from .sync_service import _persist_media_page

        page = self.media_page(
            ["in-range-media", "missing-timestamp-media"],
            next_cursor="next-page-cursor",
        )
        page["data"][1].pop("timestamp")

        eligible, next_cursor, has_more = _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )

        self.assertEqual(eligible, ["in-range-media"])
        self.assertEqual(next_cursor, "next-page-cursor")
        self.assertTrue(has_more)
        self.assertEqual(InsightsContentSnapshotItem.objects.count(), 1)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 1)

    def test_instagram_page_bulk_upsert_creates_one_pair_for_duplicate_media_ids(self):
        from .sync_service import _InsightsSqlTimingCollector, _persist_media_page

        page = self.media_page([
            "duplicate-media", "interleaved-media", "duplicate-media",
        ])
        page["data"][0]["caption"] = "First caption"
        page["data"][0]["like_count"] = 7
        page["data"][1]["caption"] = "Interleaved caption"
        page["data"][2]["caption"] = "Final caption"
        page["data"][2]["like_count"] = 99

        collector = _InsightsSqlTimingCollector()
        with connection.execute_wrapper(collector):
            eligible, next_cursor, has_more = _persist_media_page(
                state=self.state,
                account=self.account,
                page=page,
                since=self.since,
                until=self.until,
                timing_collector=collector,
            )

        self.assertEqual(
            eligible,
            ["duplicate-media", "interleaved-media", "duplicate-media"],
        )
        self.assertEqual(next_cursor, "")
        self.assertFalse(has_more)
        self.assertEqual(
            InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state,
                provider_media_id="duplicate-media",
                is_deleted=False,
            ).count(),
            1,
        )
        self.assertEqual(
            InsightsMediaSnapshot.objects.filter(
                social_account=self.account,
                provider_media_id="duplicate-media",
                is_deleted=False,
            ).count(),
            1,
        )
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="duplicate-media",
            is_deleted=False,
        )
        media = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="duplicate-media",
            is_deleted=False,
        )
        self.assertEqual(content_item.caption, "Final caption")
        self.assertEqual(media.caption, "Final caption")
        self.assertEqual(content_item.metrics["likes"]["value"], 7)
        self.assertEqual(media.metrics["likes"]["value"], 7)
        self.assertIsNotNone(content_item.created_at)
        self.assertIsNotNone(content_item.updated_at)
        self.assertIsNotNone(media.created_at)
        self.assertIsNotNone(media.updated_at)
        self.assertLessEqual(collector.query_count(), 9)

    def test_instagram_page_bulk_upsert_updates_existing_snapshot_metadata(self):
        from .sync_service import _persist_media_page

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(["metadata-update"]),
            since=self.since,
            until=self.until,
        )
        page = self.media_page(["metadata-update"])
        page["data"][0]["caption"] = "Updated caption"
        preserved_fetched_at = timezone.now() - timedelta(days=1)
        media = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="metadata-update",
            is_deleted=False,
        )
        media.metrics = {"retained": {"value": 41}}
        media.fetched_at = preserved_fetched_at
        media.save(update_fields=("metrics", "fetched_at", "updated_at"))
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="metadata-update",
            is_deleted=False,
        )
        content_item.metrics = {"retained": {"value": 42}}
        content_item.fetched_at = preserved_fetched_at
        content_item.save(update_fields=("metrics", "fetched_at", "updated_at"))
        media_created_at = media.created_at
        content_created_at = content_item.created_at
        media_updated_at = media.updated_at
        content_updated_at = content_item.updated_at

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )

        content_item.refresh_from_db()
        media.refresh_from_db()
        self.assertEqual(content_item.caption, "Updated caption")
        self.assertEqual(media.caption, "Updated caption")
        self.assertGreater(content_item.updated_at, content_updated_at)
        self.assertGreater(media.updated_at, media_updated_at)
        self.assertEqual(content_item.created_at, content_created_at)
        self.assertEqual(media.created_at, media_created_at)
        self.assertEqual(content_item.metrics, {"retained": {"value": 42}})
        self.assertEqual(media.metrics, {"retained": {"value": 41}})
        self.assertEqual(content_item.fetched_at, preserved_fetched_at)
        self.assertEqual(media.fetched_at, preserved_fetched_at)

    def test_instagram_page_bulk_upsert_skips_unchanged_media_updates(self):
        from .sync_service import _InsightsSqlTimingCollector, _persist_media_page

        page = self.media_page(["unchanged-media"])
        _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )
        media = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="unchanged-media",
            is_deleted=False,
        )
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="unchanged-media",
            is_deleted=False,
        )
        original_updated_at = media.updated_at
        original_content_updated_at = content_item.updated_at
        collector = _InsightsSqlTimingCollector()
        with connection.execute_wrapper(collector):
            _persist_media_page(
                state=self.state,
                account=self.account,
                page=page,
                since=self.since,
                until=self.until,
                timing_collector=collector,
            )

        summary = collector.snapshot()
        media_sql = summary["sql"]["media_snapshot_persistence"]
        content_sql = summary["sql"]["content_snapshot_persistence"]
        self.assertEqual(media_sql.get("update_media", {}).get("count", 0), 0)
        self.assertEqual(content_sql.get("update_content", {}).get("count", 0), 0)
        self.assertLessEqual(summary["query_count"], 2)
        media.refresh_from_db()
        content_item.refresh_from_db()
        self.assertEqual(media.updated_at, original_updated_at)
        self.assertEqual(content_item.updated_at, original_content_updated_at)

    def test_instagram_page_bulk_upsert_reconciles_concurrent_insert_conflicts(self):
        from .sync_service import _persist_media_page

        content_manager = InsightsContentSnapshotItem.objects
        media_manager = InsightsMediaSnapshot.objects
        content_fetched_at = timezone.now() - timedelta(days=2)
        media_fetched_at = timezone.now() - timedelta(days=3)

        def create_content_conflict(candidates, **kwargs):
            self.assertTrue(kwargs.get("ignore_conflicts"))
            for candidate in candidates:
                content_manager.create(
                    sync_state=candidate.sync_state,
                    provider_media_id=candidate.provider_media_id,
                    media_type=candidate.media_type,
                    caption="Concurrent content caption",
                    permalink=candidate.permalink,
                    published_at=candidate.published_at,
                    api_version=candidate.api_version,
                    metrics={"concurrent": {"value": 51}},
                    fetched_at=content_fetched_at,
                )
            return []

        def create_media_conflict(candidates, **kwargs):
            self.assertTrue(kwargs.get("ignore_conflicts"))
            for candidate in candidates:
                media_manager.create(
                    social_account=candidate.social_account,
                    provider_media_id=candidate.provider_media_id,
                    media_type=candidate.media_type,
                    caption="Concurrent media caption",
                    permalink=candidate.permalink,
                    published_at=candidate.published_at,
                    api_version=candidate.api_version,
                    metrics={"concurrent": {"value": 52}},
                    fetched_at=media_fetched_at,
                )
            return []

        with (
            patch.object(content_manager, "bulk_create", side_effect=create_content_conflict),
            patch.object(media_manager, "bulk_create", side_effect=create_media_conflict),
        ):
            _persist_media_page(
                state=self.state,
                account=self.account,
                page=self.media_page(["conflicting-media"]),
                since=self.since,
                until=self.until,
            )

        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="conflicting-media",
            is_deleted=False,
        )
        media = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="conflicting-media",
            is_deleted=False,
        )
        self.assertEqual(content_item.caption, "")
        self.assertEqual(media.caption, "")
        self.assertEqual(content_item.metrics, {"concurrent": {"value": 51}})
        self.assertEqual(media.metrics, {"concurrent": {"value": 52}})
        self.assertEqual(content_item.fetched_at, content_fetched_at)
        self.assertEqual(media.fetched_at, media_fetched_at)

    def test_instagram_page_bulk_upsert_missing_refetch_row_rolls_back(self):
        from .sync_service import _fenced_stage_transaction, _persist_media_page, claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)
        self.state.checkpoint = {"stable_checkpoint": "before"}
        self.state.items_discovered = 4
        self.state.save(update_fields=("checkpoint", "items_discovered", "updated_at"))

        with self.assertRaisesRegex(IntegrityError, "Media snapshot page persistence"):
            with _fenced_stage_transaction(**claim) as (locked, _work):
                locked.checkpoint = {"stable_checkpoint": "tentative"}
                locked.items_discovered = 5
                locked.save(update_fields=("checkpoint", "items_discovered", "updated_at"))
                with patch.object(InsightsMediaSnapshot.objects, "bulk_create", return_value=[]):
                    _persist_media_page(
                        state=locked,
                        account=self.account,
                        page=self.media_page(["missing-refetch-media"]),
                        since=self.since,
                        until=self.until,
                    )

        self.assertFalse(
            InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state,
                provider_media_id="missing-refetch-media",
                is_deleted=False,
            ).exists(),
        )
        self.assertFalse(
            InsightsMediaSnapshot.objects.filter(
                social_account=self.account,
                provider_media_id="missing-refetch-media",
                is_deleted=False,
            ).exists(),
        )
        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint, {"stable_checkpoint": "before"})
        self.assertEqual(self.state.items_discovered, 4)

    def test_instagram_page_bulk_upsert_unexpected_content_update_count_rolls_back(self):
        self._assert_instagram_page_bulk_update_count_mismatch_rolls_back(
            InsightsContentSnapshotItem,
            "content-update-count-mismatch",
        )

    def test_instagram_page_bulk_upsert_unexpected_media_update_count_rolls_back(self):
        self._assert_instagram_page_bulk_update_count_mismatch_rolls_back(
            InsightsMediaSnapshot,
            "media-update-count-mismatch",
        )

    def _assert_instagram_page_bulk_update_count_mismatch_rolls_back(self, model, media_id):
        from .sync_service import _persist_media_page

        page = self.media_page([media_id])
        _persist_media_page(
            state=self.state,
            account=self.account,
            page=page,
            since=self.since,
            until=self.until,
        )
        original_caption = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id=media_id,
            is_deleted=False,
        ).caption
        page["data"][0]["caption"] = "Changed before mismatch"
        manager = model.objects
        original_bulk_update = manager.bulk_update

        def update_then_report_mismatch(objects, fields, **kwargs):
            updated = original_bulk_update(objects, fields, **kwargs)
            return max(0, updated - 1)

        original_checkpoint = {"stable_checkpoint": media_id}
        self.state.checkpoint = original_checkpoint
        self.state.save(update_fields=("checkpoint", "updated_at"))
        with self.assertRaisesRegex(IntegrityError, "snapshot page persistence updated"):
            with transaction.atomic():
                self.state.checkpoint = {"tentative_checkpoint": media_id}
                self.state.save(update_fields=("checkpoint", "updated_at"))
                with patch.object(
                    manager,
                    "bulk_update",
                    side_effect=update_then_report_mismatch,
                ):
                    _persist_media_page(
                        state=self.state,
                        account=self.account,
                        page=page,
                        since=self.since,
                        until=self.until,
                    )

        self.state.refresh_from_db()
        media = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id=media_id,
            is_deleted=False,
        )
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id=media_id,
            is_deleted=False,
        )
        self.assertEqual(self.state.checkpoint, original_checkpoint)
        self.assertEqual(media.caption, original_caption)
        self.assertEqual(content_item.caption, original_caption)

    def test_instagram_page_bulk_upsert_replaces_soft_deleted_rows_with_live_rows(self):
        from .sync_service import _persist_media_page

        deleted_content = InsightsContentSnapshotItem.objects.create(
            sync_state=self.state,
            provider_media_id="soft-deleted-media",
            api_version=self.state.api_version,
            metrics={"retained": True},
            is_deleted=True,
        )
        deleted_media = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="soft-deleted-media",
            api_version="v26.0",
            metrics={"retained": True},
            is_deleted=True,
        )

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(["soft-deleted-media"]),
            since=self.since,
            until=self.until,
        )

        self.assertTrue(
            InsightsContentSnapshotItem.objects.get(id=deleted_content.id).is_deleted,
        )
        self.assertTrue(
            InsightsMediaSnapshot.objects.get(id=deleted_media.id).is_deleted,
        )
        self.assertEqual(
            InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state,
                provider_media_id="soft-deleted-media",
                is_deleted=False,
            ).count(),
            1,
        )
        self.assertEqual(
            InsightsMediaSnapshot.objects.filter(
                social_account=self.account,
                provider_media_id="soft-deleted-media",
                is_deleted=False,
            ).count(),
            1,
        )

    def test_instagram_page_bulk_upsert_and_checkpoint_roll_back_together(self):
        from .sync_service import (
            _fenced_stage_transaction,
            _persist_media_page,
            claim_stage_work,
        )

        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)

        with self.assertRaisesRegex(RuntimeError, "rollback page persistence"):
            with _fenced_stage_transaction(**claim) as (locked, _work):
                _persist_media_page(
                    state=locked,
                    account=self.account,
                    page=self.media_page(["rollback-page-media"]),
                    since=self.since,
                    until=self.until,
                )
                locked.checkpoint = {"pending_media_ids": ["rollback-page-media"]}
                locked.items_discovered = 1
                locked.save(update_fields=("checkpoint", "items_discovered", "updated_at"))
                raise RuntimeError("rollback page persistence")

        self.assertFalse(
            InsightsContentSnapshotItem.objects.filter(
                sync_state=self.state,
                provider_media_id="rollback-page-media",
                is_deleted=False,
            ).exists(),
        )
        self.assertFalse(
            InsightsMediaSnapshot.objects.filter(
                social_account=self.account,
                provider_media_id="rollback-page-media",
                is_deleted=False,
            ).exists(),
        )
        self.state.refresh_from_db()
        self.assertNotIn("pending_media_ids", self.state.checkpoint)
        self.assertEqual(self.state.items_discovered, 0)

    def test_classified_media_failure_preserves_existing_available_metrics(self):
        from .sync_service import _store_media_metrics

        fetched_at = timezone.now() - timedelta(days=1)
        media = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="saved-media",
            api_version="v26.0",
            metrics={"reach": {"value": 0, "availability": "available"}},
            fetched_at=fetched_at,
        )

        stored = _store_media_metrics(
            account=self.account,
            media_id=media.provider_media_id,
            metrics={"reach": {"value": None, "availability": "provider_error"}},
            preserve_available=True,
        )

        media.refresh_from_db()
        self.assertFalse(stored)
        self.assertEqual(media.metrics["reach"]["value"], 0)
        self.assertEqual(media.metrics["reach"]["availability"], "available")
        self.assertEqual(media.fetched_at, fetched_at)

    def test_partial_media_refresh_keeps_good_values_and_updates_available_metrics(self):
        from .sync_service import _store_media_metrics

        media = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="partially-refreshed-media",
            api_version="v26.0",
            metrics={
                "reach": {"value": 0, "availability": "available"},
                "views": {"value": 10, "availability": "available"},
            },
            fetched_at=timezone.now() - timedelta(days=1),
        )

        _store_media_metrics(
            account=self.account,
            media_id=media.provider_media_id,
            metrics={
                "reach": {"value": None, "availability": "provider_error"},
                "views": {"value": 15, "availability": "available"},
            },
            preserve_available=True,
        )

        media.refresh_from_db()
        self.assertEqual(media.metrics["reach"]["value"], 0)
        self.assertEqual(media.metrics["reach"]["availability"], "available")
        self.assertEqual(media.metrics["views"]["value"], 15)

    def _prepare_retry_with_second_page_pending(self):
        from .sync_service import _persist_media_page, process_content_sync_batch

        first_page_ids = [f"media-{number}" for number in range(25)]
        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(first_page_ids, next_cursor="page-two-cursor"),
            since=self.since,
            until=self.until,
        )
        # Keep the same attempt active: explicit user refreshes create a new
        # version, while Celery continuations resume this checkpoint in place.
        self.state.status = InsightsSyncStatus.SYNCING
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.provider_cursor = "first-page-start"
        self.state.items_discovered = 25
        self.state.items_processed = 5
        self.state.items_total = 25
        self.state.checkpoint = {
            "pending_media_ids": first_page_ids,
            "offset": 5,
            "next_cursor": "page-two-cursor",
            "has_more": True,
            "pages_fetched": 1,
            "max_pages": 1,
            "stop_reason": "page_ceiling_reached",
        }
        self.state.save()
        self.assertEqual(self.state.checkpoint["pending_media_ids"], first_page_ids)
        self.assertEqual(self.state.checkpoint["offset"], 5)
        self.assertEqual(self.state.checkpoint["next_cursor"], "page-two-cursor")
        self.assertTrue(self.state.checkpoint["has_more"])
        self.assertEqual(self.state.provider_cursor, "first-page-start")
        self.assertEqual(self.state.items_total, 25)

        with override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1):
            with patch("apps.insights.sync_service._instagram_graph_get") as graph_get:
                graph_get.side_effect = [self.metrics_response() for _ in range(20)]
                # Two task batches consume the 20 media IDs left after offset 5.
                for _ in range(2):
                    self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 25)
        self.assertEqual(self.state.items_processed, 25)
        self.assertEqual(self.state.items_total, 25)
        self.assertEqual(self.state.provider_cursor, "page-two-cursor")

        with patch("apps.insights.sync_service._instagram_graph_get") as graph_get:
            graph_get.side_effect = [
                self.media_page([f"media-{number}" for number in range(25, 50)], next_cursor="page-three-cursor"),
                self.metrics_response(),
            ]
            with patch(
                "apps.insights.sync_service._store_media_metrics_batch",
                side_effect=RuntimeError("stop after durable page discovery"),
            ):
                with self.assertRaisesRegex(RuntimeError, "stop after durable page discovery"):
                    self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 50)
        self.assertEqual(self.state.items_processed, 25)
        self.assertEqual(self.state.items_total, 50)
        # The injected exception interrupts the service-level test helper before
        # the Celery wrapper can record/release the claim. Model a retryable
        # handoff while keeping the durable page-discovery checkpoint intact.
        self.content_work.refresh_from_db()
        self.content_work.status = InsightsSyncWorkStatus.PENDING
        self.content_work.claim_token = None
        self.content_work.claimed_at = None
        self.content_work.heartbeat_at = None
        self.content_work.lease_expires_at = None
        self.content_work.save(
            update_fields=(
                "status",
                "claim_token",
                "claimed_at",
                "heartbeat_at",
                "lease_expires_at",
                "updated_at",
            )
        )
        return process_content_sync_batch

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_initial_active_page_discovery_keeps_items_total_null(self, graph_get):
        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="next-page-cursor"),
            self.metrics_response(),
        ]

        from .sync_service import process_content_sync_batch

        self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 1)
        self.assertEqual(self.state.items_processed, 1)
        self.assertIsNone(self.state.items_total)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_consecutive_empty_pages_are_checkpointed_and_coalesced_before_later_eligible_page(self, graph_get):
        pages = [
            self.media_page([], next_cursor="empty-page-two"),
            self.media_page([], next_cursor="eligible-page"),
            self.media_page(["media-after-empty-pages"], next_cursor="final-page"),
            self.metrics_response(),
        ]
        checkpoint_observations = []

        def return_page(*args, **kwargs):
            if graph_get.call_count > 1 and len(checkpoint_observations) < 2:
                self.state.refresh_from_db()
                checkpoint_observations.append(
                    (self.state.checkpoint.get("pages_fetched"), self.state.checkpoint.get("next_cursor"))
                )
            return pages.pop(0)

        graph_get.side_effect = return_page

        result = self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(checkpoint_observations, [(1, "empty-page-two"), (2, "eligible-page")])
        self.assertTrue(result["continue"])
        self.assertEqual(self.state.items_discovered, 1)
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(self.state.checkpoint["pages_fetched"], 3)
        self.assertNotIn("pending_media_ids", self.state.checkpoint)
        self.assertEqual(self.state.provider_cursor, "final-page")
        page_calls = [
            call for call in graph_get.call_args_list
            if call.args[1].endswith("/media")
        ]
        self.assertEqual(len(page_calls), 3)
        self.assertNotIn("after", page_calls[0].kwargs["params"])
        self.assertEqual(page_calls[1].kwargs["params"]["after"], "empty-page-two")
        self.assertEqual(page_calls[2].kwargs["params"]["after"], "eligible-page")

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_final_empty_page_without_cursor_completes_normally(self, graph_get):
        outside_range_page = self.media_page(["outside-range"], next_cursor="next-page-cursor")
        outside_range_page["data"][0]["timestamp"] = "2026-10-01T12:00:00+0000"
        graph_get.side_effect = [outside_range_page, {"data": [], "paging": {}}]

        first = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(first["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_processed, 0)
        self.assertEqual(self.state.items_total, 0)
        self.assertEqual(self.state.items_discovered, 0)
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(graph_get.call_count, 2)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_empty_page_ceiling_uses_existing_continuation_without_extra_page_request(self, graph_get):
        graph_get.return_value = self.media_page([], next_cursor="next-empty-page")

        result = self._process_content_batch()

        self.state.refresh_from_db()
        self.assertTrue(result["continue"])
        self.assertEqual(graph_get.call_count, 1)
        self.assertEqual(self.state.items_discovered, 0)
        self.assertEqual(self.state.provider_cursor, "next-empty-page")
        self.assertEqual(self.state.checkpoint["pages_fetched"], 0)
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_empty_page_retry_resumes_from_last_checkpoint_cursor(self, graph_get):
        graph_get.side_effect = [
            self.media_page([], next_cursor="durable-next-cursor"),
            InstagramAPIError(
                "Temporary provider failure",
                status_code=503,
                error_payload={"error": {"code": 999}},
            ),
        ]
        failed = self._process_content_batch()
        self.assertTrue(failed["retryable"])
        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint["pages_fetched"], 1)
        self.assertEqual(self.state.checkpoint["next_cursor"], "durable-next-cursor")
        self.assertEqual(self.state.provider_cursor, "")

        self.content_work.refresh_from_db()
        self.content_work.status = InsightsSyncWorkStatus.PENDING
        self.content_work.claim_token = None
        self.content_work.claimed_at = None
        self.content_work.heartbeat_at = None
        self.content_work.lease_expires_at = None
        self.content_work.save(update_fields=(
            "status", "claim_token", "claimed_at", "heartbeat_at", "lease_expires_at", "updated_at",
        ))
        graph_get.side_effect = [{"data": [], "paging": {}}]

        resumed = self._process_content_batch()

        self.assertEqual(resumed["content_status"], InsightsSyncStatus.COMPLETE)
        page_calls = [
            call for call in graph_get.call_args_list
            if call.args[1].endswith("/media")
        ]
        self.assertEqual(page_calls[-1].kwargs["params"]["after"], "durable-next-cursor")

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_stale_generation_cannot_commit_coalesced_instagram_page(self, graph_get):
        from .sync_service import StaleInsightsWorkClaim, claim_stage_work, process_content_sync_batch

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)
        InsightsSyncWork.objects.filter(id=self.content_work.id).update(generation=claim["generation"] + 1)
        graph_get.return_value = self.media_page([], next_cursor="must-not-persist")

        with self.assertRaises(StaleInsightsWorkClaim):
            process_content_sync_batch(claim=claim)

        self.state.refresh_from_db()
        self.assertNotIn("next_cursor", self.state.checkpoint)
        self.assertEqual(self.state.items_discovered, 0)

    def test_partial_retry_discovery_advances_known_total_before_processing(self):
        process_content_sync_batch = self._prepare_retry_with_second_page_pending()

        with (
            override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1),
            patch("apps.insights.sync_service.INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE", 1),
            patch(
                "apps.insights.sync_service._instagram_graph_get",
                return_value=self.metrics_response(),
            ),
        ):
            self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 50)
        self.assertEqual(self.state.items_processed, 26)
        self.assertEqual(self.state.items_total, 50)
        self.assertLessEqual(self.state.items_processed, self.state.items_total)

    def test_classified_media_failure_after_new_discovery_advances_processed_safely(self):
        process_content_sync_batch = self._prepare_retry_with_second_page_pending()
        provider_error = InstagramAPIError(
            "Media item unavailable.",
            status_code=400,
            error_payload={"error": {"code": 100, "message": "Object does not exist."}},
        )

        with patch(
            "apps.insights.sync_service._instagram_graph_get",
            side_effect=provider_error,
        ), patch("apps.insights.sync_service.INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE", 1):
            self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(self.state.items_discovered, 50)
        self.assertEqual(self.state.items_processed, 26)
        self.assertEqual(self.state.items_total, 50)
        self.assertLessEqual(self.state.items_processed, self.state.items_total)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_media_upsert_preserves_real_zero_values_and_completes(self, graph_get):
        self.state.provider_cursor = "cursor-to-clear-on-complete"
        self.state.save(update_fields=("provider_cursor", "updated_at"))
        graph_get.side_effect = [
            self.media_page(["media-1"]),
            self.metrics_response(reach=0),
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()

        from .sync_service import _persist_media_page

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(["media-1"]),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(result["status"], InsightsSyncStatus.COMPLETE)
        snapshot = InsightsMediaSnapshot.objects.get(
            social_account=self.account,
            provider_media_id="media-1",
        )
        self.assertEqual(snapshot.metrics["reach"]["value"], 0)
        self.assertEqual(snapshot.metrics["reach"]["availability"], "available")
        self.assertEqual(snapshot.metrics["engagement"]["value"], 1)
        self.assertEqual(InsightsMediaSnapshot.objects.filter(provider_media_id="media-1").count(), 1)
        self.assertEqual(graph_get.call_count, 2)
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(self.state.items_total, 1)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_missing_metric_is_unavailable_and_results_in_partial_sync(self, graph_get):
        self.state.provider_cursor = "cursor-to-retain-on-partial"
        self.state.save(update_fields=("provider_cursor", "updated_at"))
        graph_get.side_effect = [
            self.media_page(["media-1"]),
            self.metrics_response(include_engagement=False),
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()
        snapshot = InsightsMediaSnapshot.objects.get(provider_media_id="media-1")

        self.assertEqual(result["status"], InsightsSyncStatus.PARTIAL)
        self.assertIsNone(snapshot.metrics["engagement"]["value"])
        self.assertEqual(snapshot.metrics["engagement"]["availability"], "unavailable")
        self.state.refresh_from_db()
        self.assertEqual(self.state.provider_cursor, "cursor-to-retain-on-partial")
        self.assertEqual(self.state.checkpoint["pending_media_ids"], ["media-1"])
        self.assertEqual(self.state.checkpoint["offset"], 1)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_batch_is_bounded_and_resume_uses_checkpoint(self, graph_get):
        media_ids = [f"media-{number}" for number in range(11)]
        graph_get.side_effect = [
            self.media_page(media_ids, next_cursor="cursor-1"),
            *[self.metrics_response() for _ in range(11)],
            {"data": [], "paging": {}},
        ]

        from .sync_service import process_content_sync_batch
        first = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(first["status"], InsightsSyncStatus.SYNCING)
        self.assertEqual(first["processed"], 10)
        self.assertEqual(self.state.items_processed, 10)
        self.assertEqual(self.state.checkpoint["offset"], 10)
        self.assertEqual(graph_get.call_count, 11)

        second = self._process_content_batch()
        self.assertEqual(second["status"], InsightsSyncStatus.SYNCING)
        self.state.refresh_from_db()
        self.assertEqual(self.state.items_processed, 11)
        self.assertNotIn("offset", self.state.checkpoint)
        self.assertEqual(self.state.provider_cursor, "cursor-1")
        third = self._process_content_batch()
        self.assertEqual(third["status"], InsightsSyncStatus.COMPLETE)
        # Resume consumes the saved eleventh ID without refetching the media page.
        self.assertEqual(graph_get.call_count, 13)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 11)

    def test_instagram_batch_size_is_ten_and_facebook_batch_size_stays_five(self):
        from .sync_service import (
            CONTENT_INSIGHTS_BATCH_SIZE,
            INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE,
            _content_insights_batch_size,
        )

        self.assertEqual(INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE, 10)
        self.assertEqual(_content_insights_batch_size(SocialPlatform.INSTAGRAM), 10)
        self.assertEqual(CONTENT_INSIGHTS_BATCH_SIZE, 5)
        self.assertEqual(_content_insights_batch_size(SocialPlatform.FACEBOOK), 5)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_instagram_batch_retry_resumes_at_failed_id_and_keeps_prior_metrics(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        media_ids = [f"retry-media-{number}" for number in range(12)]
        graph_get.side_effect = [
            self.media_page(media_ids),
            self.metrics_response(reach=42),
            InstagramAPIError(
                "Temporary provider failure",
                status_code=429,
                error_payload={"error": {"code": 4, "message": "Rate limited"}},
            ),
        ]
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        task_kwargs = {
            "work_id": str(self.content_work.id),
            "generation": self.content_work.generation,
            "sync_state_id": str(self.state.id),
            "stage": "content",
            "dispatched_at": timezone.now().isoformat(),
            "batch_number": 1,
            "handoff_count": 0,
        }

        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="instagram-retry-continuation"),
        ) as continuation_dispatch:
            first = sync_instagram_content_batch_task.run(**task_kwargs)
            self.state.refresh_from_db()
            self.content_work.refresh_from_db()
            self.assertEqual(first["status"], "retrying")
            self.assertEqual(self.state.checkpoint["offset"], 1)
            self.assertEqual(self.state.items_processed, 1)
            self.assertEqual(
                InsightsMediaSnapshot.objects.get(provider_media_id=media_ids[0])
                .metrics["reach"]["value"],
                42,
            )
            self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)

            self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
            self.content_work.next_attempt_at = None
            self.content_work.save(update_fields=("status", "next_attempt_at", "updated_at"))
            graph_get.side_effect = [
                self.metrics_response(reach=number)
                for number in range(2, 13)
            ]

            second = sync_instagram_content_batch_task.run(**task_kwargs)
            self.state.refresh_from_db()
            self.assertTrue(second["continue"])
            self.assertEqual(self.state.items_processed, 11)
            self.assertEqual(self.state.checkpoint["offset"], 11)
            task_kwargs = continuation_dispatch.call_args.kwargs["kwargs"]
            third = sync_instagram_content_batch_task.run(**task_kwargs)

        self.state.refresh_from_db()
        self.assertEqual(third["status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_processed, 12)
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(
            InsightsMediaSnapshot.objects.get(provider_media_id=media_ids[0])
            .metrics["reach"]["value"],
            42,
        )
        self.assertEqual(graph_get.call_count, 14)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=1,
    )
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_duplicate_media_ids_are_persisted_once_with_last_metrics_and_existing_values_kept(self, graph_get):
        from .sync_service import _persist_media_page

        media_ids = ["duplicate-group-media", "other-group-media", "duplicate-group-media"]
        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(media_ids),
            since=self.since,
            until=self.until,
        )
        media = InsightsMediaSnapshot.objects.get(provider_media_id=media_ids[0])
        media.metrics = {}
        media.save(update_fields=("metrics", "updated_at"))
        self.state.checkpoint = {
            "pending_media_ids": media_ids, "offset": 0, "has_more": False,
            "pages_fetched": 1, "max_pages": 8,
        }
        self.state.items_discovered = len(media_ids)
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.save()
        media.metrics = {
            "legacy_metric": {"value": 77, "availability": "available"},
            "reach": {"value": 5, "availability": "available"},
        }
        media.save(update_fields=("metrics", "updated_at"))
        content = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state, provider_media_id=media_ids[0],
        )
        content.metrics = {"legacy_metric": {"value": 88, "availability": "available"}}
        content.save(update_fields=("metrics", "updated_at"))
        graph_get.side_effect = [
            self.metrics_response(reach=11),
            self.metrics_response(reach=22),
            self.metrics_response(reach=33),
        ]

        self._process_content_batch()

        media.refresh_from_db()
        content.refresh_from_db()
        self.assertEqual(media.metrics["reach"]["value"], 33)
        self.assertEqual(content.metrics["reach"]["value"], 33)
        self.assertEqual(media.metrics["legacy_metric"]["value"], 77)
        self.assertEqual(content.metrics["legacy_metric"]["value"], 88)
        self.assertEqual(InsightsMediaSnapshot.objects.filter(provider_media_id=media_ids[0]).count(), 1)
        self.assertEqual(InsightsContentSnapshotItem.objects.filter(
            sync_state=self.state, provider_media_id=media_ids[0], is_deleted=False,
        ).count(), 1)
        self.assertEqual(self.state.items_processed, 3)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_metrics_write_failure_rolls_back_group_and_checkpoint(self, graph_get):
        from .sync_service import _persist_media_page, _store_media_metrics_batch

        media_ids = ["rollback-media-1", "rollback-media-2"]
        _persist_media_page(
            state=self.state, account=self.account, page=self.media_page(media_ids),
            since=self.since, until=self.until,
        )
        for media_id in media_ids:
            media = InsightsMediaSnapshot.objects.get(provider_media_id=media_id)
            media.metrics = {}
            media.save(update_fields=("metrics", "updated_at"))
        self.state.checkpoint = {
            "pending_media_ids": media_ids, "offset": 0, "has_more": False,
            "pages_fetched": 1, "max_pages": 8,
        }
        self.state.items_discovered = len(media_ids)
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.save()
        graph_get.side_effect = [self.metrics_response(reach=1), self.metrics_response(reach=2)]

        def write_then_fail(**kwargs):
            _store_media_metrics_batch(**kwargs)
            raise IntegrityError("injected batch persistence failure")

        with patch(
            "apps.insights.sync_service._store_media_metrics_batch",
            side_effect=write_then_fail,
        ), self.assertRaisesRegex(IntegrityError, "injected batch persistence failure"):
            self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint["offset"], 0)
        self.assertEqual(self.state.items_processed, 0)
        self.assertNotIn("reach", InsightsMediaSnapshot.objects.get(
            provider_media_id=media_ids[0],
        ).metrics)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_page_ceiling_rearms_and_preserves_pending_page_for_automatic_continuation(self, graph_get):
        media_ids = [f"media-{number}" for number in range(6)]
        self.state.provider_cursor = "input-cursor"
        self.state.save(update_fields=("provider_cursor", "updated_at"))
        graph_get.side_effect = [
            self.media_page(media_ids, next_cursor="next-page-cursor"),
            *[self.metrics_response() for _ in range(6)],
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()
        self.state.refresh_from_db()

        self.assertTrue(result["continue"])
        self.assertEqual(result["status"], InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.provider_cursor, "input-cursor")
        self.assertEqual(self.state.checkpoint["pending_media_ids"], media_ids)
        self.assertEqual(self.state.checkpoint["offset"], 6)
        self.assertEqual(self.state.checkpoint["next_cursor"], "next-page-cursor")
        self.assertEqual(self.state.checkpoint["pages_fetched"], 0)
        self.assertNotIn("max_pages", self.state.checkpoint)
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.state.items_total, self.state.items_discovered)
        self.assertEqual(graph_get.call_count, 7)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 6)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._dispatch_sync_tasks")
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_partial_retry_resumes_pending_ids_and_resets_attempt_page_counter(
        self, graph_get, _dispatch
    ):
        media_ids = [f"media-{number}" for number in range(6)]
        from .sync_service import _persist_media_page

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(media_ids, next_cursor="next-page-cursor"),
            since=self.since,
            until=self.until,
        )
        self.state.status = InsightsSyncStatus.SYNCING
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.provider_cursor = "input-cursor"
        self.state.items_discovered = len(media_ids)
        self.state.checkpoint = {
            "pending_media_ids": media_ids,
            "offset": 5,
            "next_cursor": "next-page-cursor",
            "has_more": True,
            "pages_fetched": 1,
            "max_pages": 8,
            "stop_reason": "page_ceiling_reached",
        }
        self.state.save()
        graph_get.side_effect = [
            self.metrics_response(),
            self.media_page(["media-6"]),
            self.metrics_response(),
        ]

        from .sync_service import process_content_sync_batch

        self.state.refresh_from_db()
        self.assertEqual(self.state.provider_cursor, "input-cursor")
        self.assertEqual(self.state.checkpoint["pending_media_ids"], media_ids)
        self.assertEqual(self.state.checkpoint["offset"], 5)

        with override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1):
            resumed = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint["max_pages"], 1)
        self.assertEqual(resumed["status"], InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(self.state.provider_cursor, "next-page-cursor")
        self.assertEqual(graph_get.call_count, 1)
        self.assertEqual(graph_get.call_args_list[0].args[1], "media-5/insights")

        next_batch = self._process_content_batch()
        self.assertEqual(next_batch["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(next_batch["status"], InsightsSyncStatus.SYNCING)
        self.assertEqual(graph_get.call_count, 3)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 7)

    @patch("apps.insights.sync_service._dispatch_sync_tasks")
    def test_active_attempt_can_resolve_changed_worker_ceiling_without_resetting_checkpoint(
        self, _dispatch
    ):
        from .sync_service import _persist_media_page

        _persist_media_page(
            state=self.state,
            account=self.account,
            page=self.media_page(["media-1"], next_cursor="next-cursor"),
            since=self.since,
            until=self.until,
        )

        self.state.status = InsightsSyncStatus.SYNCING
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.provider_cursor = "saved-cursor"
        self.state.items_discovered = 1
        self.state.checkpoint = {
            "pending_media_ids": ["media-1"],
            "offset": 0,
            "next_cursor": "next-cursor",
            "has_more": True,
            "pages_fetched": 1,
            "max_pages": 1,
            "stop_reason": "page_ceiling_reached",
        }
        self.state.save()

        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint["max_pages"], 1)
        self.assertEqual(self.state.checkpoint["pages_fetched"], 1)
        self.assertEqual(self.state.checkpoint["pending_media_ids"], ["media-1"])
        self.assertEqual(self.state.checkpoint["offset"], 0)
        self.assertEqual(self.state.checkpoint["next_cursor"], "next-cursor")
        self.assertTrue(self.state.checkpoint["has_more"])
        self.assertEqual(self.state.provider_cursor, "saved-cursor")

        with override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1):
            from .sync_service import process_content_sync_batch

            with patch("apps.insights.sync_service._instagram_graph_get") as graph_get:
                graph_get.return_value = self.metrics_response()
                first_retry_batch = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertTrue(first_retry_batch["continue"])
        self.assertEqual(self.state.checkpoint["max_pages"], 1)

        with override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=10):
            with patch("apps.insights.sync_service._instagram_graph_get") as graph_get:
                graph_get.side_effect = [
                    self.media_page(["media-2"], next_cursor="third-cursor"),
                    self.metrics_response(),
                ]
                # Finish the pending page handoff, then fetch the next page
                # using the newly configured worker ceiling.
                self._process_content_batch()
                resumed = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertTrue(resumed["continue"])
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.checkpoint["max_pages"], 10)
        self.assertEqual(self.state.checkpoint["pages_fetched"], 0)
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
        self.assertEqual(self.state.provider_cursor, "third-cursor")

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=2)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_provider_cursor_advances_only_after_page_ids_are_processed(self, graph_get):
        media_ids = [f"media-{number}" for number in range(6)]
        self.state.provider_cursor = "input-cursor"
        self.state.save(update_fields=("provider_cursor", "updated_at"))
        graph_get.side_effect = [
            self.media_page(media_ids, next_cursor="next-page-cursor"),
            *[self.metrics_response() for _ in range(6)],
            self.media_page(["media-6"]),
            self.metrics_response(),
        ]

        from .sync_service import process_content_sync_batch

        first = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(first["processed"], 6)
        self.assertEqual(self.state.provider_cursor, "next-page-cursor")
        self.assertEqual(self.state.items_processed, 6)

        second = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(second["status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_processed, 7)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_no_next_provider_page_completes_normally_at_page_ceiling(self, graph_get):
        media_ids = [f"media-{number}" for number in range(6)]
        graph_get.side_effect = [
            self.media_page(media_ids),
            *[self.metrics_response() for _ in range(6)],
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()

        self.assertEqual(result["status"], InsightsSyncStatus.COMPLETE)
        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(graph_get.call_count, 7)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 6)
        self.assertEqual(InsightsContentSnapshotItem.objects.filter(sync_state=self.state).count(), 6)
        self.assertTrue(all(
            item.metrics.get("reach", {}).get("availability") == "available"
            for item in InsightsContentSnapshotItem.objects.filter(sync_state=self.state)
        ))

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_page_ceiling_does_not_request_an_additional_provider_page(self, graph_get):
        graph_get.side_effect = [
            self.media_page([f"media-{number}" for number in range(6)], next_cursor="next"),
            *[self.metrics_response() for _ in range(6)],
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()
        self.assertEqual(graph_get.call_count, 7)
        self.assertTrue(result["continue"])
        self.state.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.provider_cursor, "")
        self.assertEqual(self.state.checkpoint["offset"], 6)

    @override_settings(
        INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1,
    )
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_bounded_content_tasks_continue_to_completion_without_another_sync_request(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="page-two-cursor"),
            self.metrics_response(),
            self.media_page(["media-2"]),
            self.metrics_response(),
        ]
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            side_effect=[
                SimpleNamespace(id="continuation-task-1"),
                SimpleNamespace(id="continuation-task-2"),
            ],
        ) as publish:
            first = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )
            self.state.refresh_from_db()
            self.content_work.refresh_from_db()
            self.assertTrue(first["continue"])
            self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)
            self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
            self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)
            self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
            self.assertEqual(self.state.checkpoint["pending_media_ids"], ["media-1"])
            self.assertEqual(self.state.checkpoint["offset"], 1)
            self.assertEqual(self.state.provider_cursor, "page-two-cursor")

            second = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )
            self.assertTrue(second["continue"])
            third = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(third["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.account_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertEqual(self.state.items_discovered, 2)
        self.assertEqual(self.state.items_processed, 2)
        self.assertEqual(
            InsightsMediaSnapshot.objects.filter(social_account=self.account).count(),
            2,
        )
        media_page_requests = [
            call for call in graph_get.call_args_list
            if call.args[1].endswith("/media")
        ]
        self.assertEqual(len(media_page_requests), 2)
        publish.assert_has_calls(
            [
                call(kwargs={
                    "work_id": str(self.content_work.id),
                    "generation": self.content_work.generation,
                    "sync_state_id": str(self.state.id),
                    "stage": "content",
                    "dispatched_at": ANY,
                    "dispatch_attempt": 1,
                    "batch_number": ANY,
                    "handoff_count": ANY,
                }, task_id=ANY),
                call(kwargs={
                    "work_id": str(self.content_work.id),
                    "generation": self.content_work.generation,
                    "sync_state_id": str(self.state.id),
                    "stage": "content",
                    "dispatched_at": ANY,
                    "dispatch_attempt": 2,
                    "batch_number": ANY,
                    "handoff_count": ANY,
                }, task_id=ANY),
            ]
        )
        self.assertEqual(publish.call_count, 2)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_automatic_continuation_dispatch_failure_remains_recoverable(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="page-two-cursor"),
            self.metrics_response(),
        ]
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            side_effect=ConnectionError("broker unavailable"),
        ):
            result = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )

        self.assertTrue(result["continue"])
        self.content_work.refresh_from_db()
        self.state.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.last_error_code, "broker_publish_failed")
        self.assertGreater(self.content_work.next_attempt_at, timezone.now())
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_invalid_credential_during_continuation_does_not_auto_chain(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        with patch(
            "apps.insights.sync_service.get_active_instagram_credential",
            return_value=None,
        ), patch.object(sync_instagram_content_batch_task, "apply_async") as publish:
            result = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.state.content_status, InsightsSyncStatus.FAILED)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        graph_get.assert_not_called()
        publish.assert_not_called()

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_exhausted_provider_retry_does_not_auto_chain(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        graph_get.side_effect = InstagramAPIError(
            "Temporary provider failure",
            status_code=503,
            error_payload={"error": {"code": 999, "message": "Temporary outage"}},
        )
        InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="media-1",
            api_version="v26.0",
            metrics={},
        )
        self.state.checkpoint = {
            "pending_media_ids": ["media-1"],
            "offset": 0,
            "next_cursor": "page-two-cursor",
            "has_more": True,
            "pages_fetched": 1,
            "max_pages": 1,
            "automatic_continuations": 1,
        }
        self.state.items_discovered = 1
        self.state.items_total = 1
        self.state.save(update_fields=("checkpoint", "items_discovered", "items_total", "updated_at"))
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.provider_retry_count = 3
        self.content_work.save(update_fields=("status", "provider_retry_count", "updated_at"))

        with patch.object(sync_instagram_content_batch_task, "apply_async") as publish:
            result = sync_instagram_content_batch_task.run(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
            )

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(result["status"], InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        publish.assert_not_called()

    @override_settings(
        INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1,
    )
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_automatic_continuation_budget_stops_at_user_retryable_partial(self, graph_get):
        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="page-two-cursor"),
            self.metrics_response(),
            self.media_page(["media-2"], next_cursor="page-three-cursor"),
            self.metrics_response(),
        ]

        first = self._process_content_batch()
        self.assertTrue(first["continue"])
        second = self._process_content_batch()
        self.assertTrue(second["continue"])
        third = self._process_content_batch()
        self.assertEqual(third["status"], InsightsSyncStatus.PARTIAL)

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.PARTIAL)
        self.assertEqual(self.state.checkpoint["automatic_continuations"], 1)
        self.assertEqual(self.state.checkpoint["stop_reason"], "automatic_continuation_budget_reached")
        self.assertEqual(self.state.provider_cursor, "page-three-cursor")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_metric_failure_at_page_ceiling_does_not_auto_continue(self, graph_get):
        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="page-two-cursor"),
            self.metrics_response(include_engagement=False),
        ]

        result = self._process_content_batch()

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(result["content_status"], InsightsSyncStatus.PARTIAL)
        self.assertNotIn("continue", result)
        self.assertEqual(self.state.error_code, "metric_unavailable")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)
        self.assertEqual(graph_get.call_count, 2)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=1)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_unusable_next_page_cursor_does_not_auto_continue(self, graph_get):
        graph_get.side_effect = [
            {"data": [{"id": "media-1", "timestamp": "2026-09-10T12:00:00+0000"}], "paging": {"next": "present"}},
            self.metrics_response(),
        ]

        result = self._process_content_batch()

        self.state.refresh_from_db()
        self.content_work.refresh_from_db()
        self.assertEqual(result["content_status"], InsightsSyncStatus.PARTIAL)
        self.assertNotIn("continue", result)
        self.assertEqual(self.state.error_code, "pagination_unavailable")
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.TERMINAL)

    @override_settings(INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT=2)
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_page_checkpoint_retains_ceiling_metadata_across_page_handoff(self, graph_get):
        graph_get.side_effect = [
            self.media_page(["media-1"], next_cursor="next"),
            self.metrics_response(),
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()
        self.state.refresh_from_db()
        self.assertEqual(result["status"], InsightsSyncStatus.SYNCING)
        self.assertEqual(
            self.state.checkpoint,
            {"pages_fetched": 1, "max_pages": 2, "automatic_continuations": 0},
        )
        self.assertEqual(self.state.provider_cursor, "next")

    def test_duplicate_sync_request_reuses_the_active_state(self):
        from .sync_service import request_insights_sync

        with patch("apps.insights.sync_service._dispatch_sync_tasks") as dispatch:
            first = request_insights_sync(
                social_account_id=self.account.id,
                since=self.since,
                until=self.until,
            )
            second = request_insights_sync(
                social_account_id=self.account.id,
                since=self.since,
                until=self.until,
            )

        self.assertEqual(first["sync_state_id"], second["sync_state_id"])
        self.assertEqual(
            InsightsSyncState.objects.filter(
                social_account=self.account,
                since=self.since,
                until=self.until,
                status__in=(InsightsSyncStatus.QUEUED, InsightsSyncStatus.SYNCING),
            ).count(),
            1,
        )
        self.assertEqual(dispatch.call_count, 0)

    def test_claim_with_supplied_sync_state_id_skips_preliminary_work_lookup(self):
        from .sync_service import claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        with transaction.atomic():
            with CaptureQueriesContext(connection) as captured:
                claim = claim_stage_work(
                    work_id=self.content_work.id,
                    generation=self.content_work.generation,
                    sync_state_id=str(self.state.id),
                )

        statements = [entry["sql"].strip().lower() for entry in captured.captured_queries]
        selects = [statement for statement in statements if statement.startswith("select")]
        self.assertIsNotNone(claim)
        self.assertEqual(len(statements), 6)
        self.assertEqual(sum(statement.startswith("savepoint") for statement in statements), 1)
        self.assertEqual(sum(statement.startswith("release savepoint") for statement in statements), 1)
        self.assertEqual(len(selects), 2)
        self.assertTrue(all("for update" in statement for statement in selects))
        self.assertEqual(claim["sync_state_id"], str(self.state.id))
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)
        self.assertIsNotNone(self.content_work.claim_token)
        self.assertGreater(self.content_work.lease_expires_at, self.content_work.claimed_at)

    def test_claim_rejects_mismatched_sync_state_id_without_claiming_work(self):
        from .sync_service import claim_stage_work

        wrong_state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since - timedelta(days=1),
            until=self.until,
            api_version="v26.0",
        )
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
            sync_state_id=str(wrong_state.id),
        )

        self.assertIsNone(claim)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)
        self.assertIsNone(self.content_work.claim_token)

    def test_claim_rejects_invalid_supplied_sync_state_id_without_database_lookup(self):
        from .sync_service import claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        with CaptureQueriesContext(connection) as captured:
            claim = claim_stage_work(
                work_id=self.content_work.id,
                generation=self.content_work.generation,
                sync_state_id="not-a-uuid",
            )

        self.assertIsNone(claim)
        self.assertEqual(captured.captured_queries, [])
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)

    def test_claim_rejects_nonexistent_supplied_sync_state_id(self):
        import uuid

        from .sync_service import claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
            sync_state_id=str(uuid.uuid4()),
        )

        self.assertIsNone(claim)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)
        self.assertIsNone(self.content_work.claim_token)

    def test_claim_without_sync_state_id_keeps_legacy_lookup_and_lease_behavior(self):
        from .sync_service import claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        with transaction.atomic():
            with CaptureQueriesContext(connection) as captured:
                claim = claim_stage_work(
                    work_id=self.content_work.id,
                    generation=self.content_work.generation,
                )

        statements = [entry["sql"].strip().lower() for entry in captured.captured_queries]
        selects = [statement for statement in statements if statement.startswith("select")]
        self.assertIsNotNone(claim)
        self.assertEqual(len(statements), 7)
        self.assertEqual(sum(statement.startswith("savepoint") for statement in statements), 1)
        self.assertEqual(sum(statement.startswith("release savepoint") for statement in statements), 1)
        self.assertEqual(len(selects), 3)
        self.assertEqual(sum("for update" in statement for statement in selects), 2)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)
        self.assertEqual(self.content_work.claim_token, claim["claim_token"])
        self.assertGreater(self.content_work.lease_expires_at, self.content_work.claimed_at)

    def test_stage_work_claim_is_atomic_and_duplicate_delivery_is_ignored(self):
        from .sync_service import claim_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
            celery_task_id="first-delivery",
        )

        self.assertIsNotNone(claim)
        self.assertIsNone(claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
            celery_task_id="duplicate-delivery",
        ))
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)
        self.assertEqual(self.content_work.celery_task_id, "first-delivery")
        self.assertIsNotNone(self.content_work.claim_token)
        self.assertGreater(self.content_work.lease_expires_at, self.content_work.claimed_at)

    def test_heartbeat_renews_lease_and_stale_claim_cannot_renew(self):
        from .sync_service import StaleInsightsWorkClaim, claim_stage_work, heartbeat_stage_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
            sync_state_id=str(self.state.id),
        )
        self.assertIsNotNone(claim)
        self.content_work.refresh_from_db()
        prior_expiry = self.content_work.lease_expires_at

        heartbeat_stage_work(claim)

        self.content_work.refresh_from_db()
        self.assertGreater(self.content_work.lease_expires_at, prior_expiry)
        self.assertGreaterEqual(self.content_work.heartbeat_at, self.content_work.claimed_at)

        InsightsSyncWork.objects.filter(id=self.content_work.id).update(generation=2)
        with self.assertRaises(StaleInsightsWorkClaim):
            heartbeat_stage_work(claim)

    def test_reconciler_recovers_expired_claim_with_new_generation_and_checkpoint_intact(self):
        from .sync_service import claim_stage_work, reconcile_insights_sync_work

        self.state.checkpoint = {
            "max_pages": 1,
            "pages_fetched": 1,
            "pending_media_ids": ["media-pending"],
            "offset": 2,
            "provider_cursor": "opaque-next",
            "next_cursor": "opaque-next",
            "has_more": True,
        }
        self.state.provider_cursor = "opaque-current"
        self.state.save(update_fields=("checkpoint", "provider_cursor", "updated_at"))
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.content_work.refresh_from_db()
        stale_claimed_at = timezone.now() - timedelta(minutes=46)
        self.content_work.claimed_at = stale_claimed_at
        self.content_work.heartbeat_at = stale_claimed_at
        self.content_work.lease_expires_at = stale_claimed_at + timedelta(minutes=40)
        self.content_work.save(
            update_fields=("claimed_at", "heartbeat_at", "lease_expires_at", "updated_at")
        )

        with patch("apps.insights.sync_service.dispatch_stage_work", return_value=True) as dispatch:
            result = reconcile_insights_sync_work()

        self.content_work.refresh_from_db()
        self.state.refresh_from_db()
        self.assertEqual(result["published"], 1)
        self.assertEqual(self.content_work.generation, claim["generation"] + 1)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertIsNone(self.content_work.claim_token)
        self.assertEqual(self.state.checkpoint["max_pages"], 1)
        self.assertEqual(self.state.checkpoint["pending_media_ids"], ["media-pending"])
        self.assertEqual(self.state.checkpoint["offset"], 2)
        self.assertEqual(self.state.provider_cursor, "opaque-current")
        dispatch.assert_called_once_with(self.content_work.id)

    def test_reconciler_does_not_take_over_unexpired_legitimate_claim(self):
        from .sync_service import claim_stage_work, reconcile_insights_sync_work

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )

        with patch("apps.insights.sync_service.dispatch_stage_work") as dispatch:
            result = reconcile_insights_sync_work()

        self.content_work.refresh_from_db()
        self.assertEqual(result["candidates"], 0)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)
        self.assertEqual(self.content_work.generation, claim["generation"])
        dispatch.assert_not_called()

    def test_dispatch_failure_keeps_due_intent_for_bounded_retry(self):
        from .sync_service import dispatch_stage_work
        from .tasks import sync_instagram_content_batch_task

        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            side_effect=ConnectionError("broker unavailable"),
        ):
            self.assertFalse(dispatch_stage_work(self.content_work.id))

        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.dispatch_attempt, 1)
        self.assertGreater(self.content_work.next_attempt_at, timezone.now())
        self.assertEqual(self.content_work.last_error_code, "broker_publish_failed")

    def test_reconciler_never_redispatches_terminal_sync_state(self):
        from .sync_service import reconcile_insights_sync_work

        self.state.status = InsightsSyncStatus.COMPLETE
        self.state.content_status = InsightsSyncStatus.COMPLETE
        self.state.save(update_fields=("status", "content_status", "updated_at"))
        self.content_work.status = InsightsSyncWorkStatus.PENDING
        self.content_work.next_attempt_at = timezone.now() - timedelta(seconds=1)
        self.content_work.save(update_fields=("status", "next_attempt_at", "updated_at"))

        with patch("apps.insights.sync_service.dispatch_stage_work") as dispatch:
            reconcile_insights_sync_work()

        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        dispatch.assert_not_called()

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_transient_provider_error_is_classified_without_losing_checkpoint(self, graph_get):
        graph_get.return_value = self.media_page(["media-1"])

        from .sync_service import process_content_sync_batch

        graph_get.side_effect = InstagramAPIError(
            "Temporary provider failure",
            status_code=429,
            error_payload={"error": {"code": 4, "message": "Rate limited"}},
        )
        result = self._process_content_batch()

        self.assertTrue(result["retryable"])
        self.assertEqual(result["error_code"], "rate_limited")
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.items_processed, 0)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_transient_error_uses_durable_bounded_retry(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        graph_get.side_effect = InstagramAPIError(
            "Temporary provider failure",
            status_code=503,
            error_payload={"error": {"code": 999, "message": "Temporary outage"}},
        )
        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        result = sync_instagram_content_batch_task.run(
            work_id=str(self.content_work.id), generation=self.content_work.generation,
        )
        self.assertEqual(result["status"], "retrying")
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.provider_retry_count, 1)
        self.assertIsNotNone(self.content_work.next_attempt_at)
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.SYNCING)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_disconnected_account_fails_without_provider_request(self, graph_get):
        from .sync_service import process_content_sync_batch

        self.account.status = SocialAccountStatus.DISCONNECTED
        self.account.save(update_fields=("status",))
        result = self._process_content_batch()

        self.assertEqual(result["status"], InsightsSyncStatus.FAILED)
        graph_get.assert_not_called()

    def test_task_arguments_and_state_do_not_contain_credentials(self):
        from .tasks import sync_account_insights_task, sync_instagram_content_batch_task

        args = repr((
            sync_account_insights_task.name,
            sync_instagram_content_batch_task.name,
            str(self.account.id),
            str(self.state.id),
            self.since.isoformat(),
            self.until.isoformat(),
        ))
        state_values = repr(self.state.checkpoint)
        self.assertNotIn("mock-token", args + state_values)
        self.assertNotIn("encrypted-test-value", args + state_values)

    @patch("apps.insights.tasks.process_content_sync_batch", side_effect=ValueError("private-token Authorization provider-body"))
    def test_unexpected_content_exception_logs_safe_task_context_and_traceback(
        self, _process
    ):
        from .tasks import sync_instagram_content_batch_task

        with self.assertLogs("apps.insights.tasks", level="ERROR") as captured:
            self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
            self.content_work.save(update_fields=("status", "updated_at"))
            sync_instagram_content_batch_task.push_request(id="insights-task-test-id")
            try:
                with self.assertRaises(ValueError):
                    sync_instagram_content_batch_task.run(
                        work_id=str(self.content_work.id), generation=self.content_work.generation,
                    )
            finally:
                sync_instagram_content_batch_task.pop_request()

        output = "\n".join(captured.output)
        self.assertIn("Traceback (most recent call last)", output)
        self.assertIn("[exception message redacted]", output)
        self.assertNotIn("private-token", output)
        self.assertNotIn("Authorization", output)
        self.assertNotIn("provider-body", output)
        record = captured.records[0]
        self.assertEqual(record.exception_type, "ValueError")
        self.assertEqual(record.sync_state_id, str(self.state.id))
        self.assertEqual(record.task_name, sync_instagram_content_batch_task.name)
        self.assertEqual(record.task_id, "insights-task-test-id")
        self.state.refresh_from_db()
        self.assertEqual(self.state.content_status, InsightsSyncStatus.FAILED)
        self.assertEqual(self.state.status, InsightsSyncStatus.FAILED)

    def _assert_stage_order(self, first_field, first_status, second_field, second_status, expected):
        from .sync_service import _update_sync_state

        InsightsSyncState.objects.filter(id=self.state.id).update(
            status=InsightsSyncStatus.QUEUED,
            account_status=InsightsSyncStatus.QUEUED,
            content_status=InsightsSyncStatus.QUEUED,
            started_at=None,
            completed_at=None,
        )
        _update_sync_state(self.state.id, **{first_field: first_status})
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertIsNone(self.state.completed_at)
        _update_sync_state(self.state.id, **{second_field: second_status})
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, expected)
        if expected in {
            InsightsSyncStatus.COMPLETE,
            InsightsSyncStatus.PARTIAL,
            InsightsSyncStatus.FAILED,
        }:
            self.assertIsNotNone(self.state.completed_at)

    def test_content_completes_before_account_keeps_overall_syncing(self):
        self._assert_stage_order(
            "content_status", InsightsSyncStatus.COMPLETE,
            "account_status", InsightsSyncStatus.COMPLETE,
            InsightsSyncStatus.COMPLETE,
        )

    def test_account_completes_before_content_keeps_overall_syncing(self):
        self._assert_stage_order(
            "account_status", InsightsSyncStatus.COMPLETE,
            "content_status", InsightsSyncStatus.COMPLETE,
            InsightsSyncStatus.COMPLETE,
        )

    def test_account_failure_wins_after_content_completes(self):
        self._assert_stage_order(
            "account_status", InsightsSyncStatus.FAILED,
            "content_status", InsightsSyncStatus.COMPLETE,
            InsightsSyncStatus.FAILED,
        )

    def test_content_failure_wins_after_account_completes(self):
        self._assert_stage_order(
            "content_status", InsightsSyncStatus.FAILED,
            "account_status", InsightsSyncStatus.COMPLETE,
            InsightsSyncStatus.FAILED,
        )

    def test_both_partial_stages_produce_partial_overall_state(self):
        self._assert_stage_order(
            "account_status", InsightsSyncStatus.PARTIAL,
            "content_status", InsightsSyncStatus.PARTIAL,
            InsightsSyncStatus.PARTIAL,
        )

    def test_content_snapshot_pointer_moves_only_after_complete(self):
        from .sync_service import _update_snapshot_slot_for_terminal_stage

        previous_state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since,
            until=self.until,
            api_version="v26.0",
            status=InsightsSyncStatus.COMPLETE,
            account_status=InsightsSyncStatus.COMPLETE,
            content_status=InsightsSyncStatus.COMPLETE,
        )
        slot = InsightsSnapshotSlot.objects.create(
            social_account=self.account,
            duration_days=(self.until - self.since).days + 1,
            published_content_sync_state=previous_state,
            active_sync_state=self.state,
        )

        with transaction.atomic():
            _update_snapshot_slot_for_terminal_stage(
                self.state, InsightsSyncWorkStage.CONTENT, InsightsSyncStatus.PARTIAL,
            )
        slot.refresh_from_db()
        self.assertEqual(slot.published_content_sync_state_id, previous_state.id)

        self.state.status = InsightsSyncStatus.COMPLETE
        self.state.content_status = InsightsSyncStatus.COMPLETE
        self.state.save(update_fields=("status", "content_status", "updated_at"))
        with transaction.atomic():
            _update_snapshot_slot_for_terminal_stage(
                self.state, InsightsSyncWorkStage.CONTENT, InsightsSyncStatus.COMPLETE,
            )
        slot.refresh_from_db()
        self.assertEqual(slot.published_content_sync_state_id, self.state.id)

    def test_one_active_and_one_terminal_stage_remains_syncing(self):
        from .sync_service import _update_sync_state

        _update_sync_state(
            self.state.id,
            account_status=InsightsSyncStatus.SYNCING,
            content_status=InsightsSyncStatus.COMPLETE,
        )
        self.state.refresh_from_db()
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertIsNone(self.state.completed_at)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_content_worker_completion_does_not_finalize_queued_account_stage(self, graph_get):
        self.state.account_status = InsightsSyncStatus.QUEUED
        self.state.save(update_fields=("account_status", "updated_at"))
        graph_get.side_effect = [
            self.media_page(["media-1"]),
            self.metrics_response(),
        ]

        from .sync_service import process_content_sync_batch

        result = self._process_content_batch()
        self.state.refresh_from_db()

        self.assertEqual(result["content_status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.status, InsightsSyncStatus.SYNCING)
        self.assertIsNone(self.state.completed_at)

    def test_late_stage_update_does_not_overwrite_terminal_overall_state(self):
        from .sync_service import _update_sync_state

        InsightsSyncState.objects.filter(id=self.state.id).update(
            status=InsightsSyncStatus.COMPLETE,
            account_status=InsightsSyncStatus.COMPLETE,
            content_status=InsightsSyncStatus.COMPLETE,
            completed_at=timezone.now(),
        )
        _update_sync_state(self.state.id, content_status=InsightsSyncStatus.SYNCING)
        self.state.refresh_from_db()

        self.assertEqual(self.state.status, InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.content_status, InsightsSyncStatus.COMPLETE)

    def test_sql_timing_collector_classifies_nested_media_storage_and_logs_no_sql_or_params(self):
        from .sync_service import (
            _InsightsSqlTimingCollector,
            _fenced_stage_transaction,
            _store_media_metrics_with_timing,
            claim_stage_work,
        )

        InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="instrumentation-media",
            api_version="v26.0",
            metrics={"likes": {"value": 1, "availability": "available"}},
        )
        collector = _InsightsSqlTimingCollector()
        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)
        sql_secret = "instrumentation-private-sql"
        parameter_secret = "instrumentation-private-parameter"
        with self.assertLogs("apps.insights.sync_service", level="DEBUG") as captured:
            with _fenced_stage_transaction(**claim, _timing_collector=collector) as (locked, _work):
                _store_media_metrics_with_timing(
                    timing_collector=collector,
                    account=self.account,
                    media_id="instrumentation-media",
                    metrics={"reach": {"value": 17, "availability": "available"}},
                    sync_state=locked,
                )
                collector.set_phase("checkpoint")
                locked.checkpoint = {"instrumentation_probe": True}
                locked.save(update_fields=("checkpoint", "updated_at"))
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 'instrumentation-private-sql'")
                    cursor.execute("SELECT %s", [parameter_secret])

        summary = collector.snapshot()
        helper_sql = summary["sql"]["helper"]
        self.assertNotIn("fence_reference_lookup", summary["sql"])
        self.assertEqual(
            summary["sql"]["fence_state_lock"]["select_for_update_sync_state"]["count"],
            1,
        )
        self.assertEqual(
            summary["sql"]["fence_work_lock"]["select_for_update_sync_work"]["count"],
            1,
        )
        self.assertEqual(helper_sql.get("savepoint_create", {}).get("count", 0), 0)
        self.assertEqual(helper_sql.get("savepoint_release", {}).get("count", 0), 0)
        self.assertEqual(helper_sql["select_for_update_media"]["count"], 1)
        self.assertEqual(helper_sql["update_media"]["count"], 1)
        self.assertEqual(helper_sql["select_for_update_content"]["count"], 1)
        self.assertEqual(helper_sql["insert_content"]["count"], 1)
        self.assertEqual(helper_sql["update_content"]["count"], 1)
        self.assertEqual(summary["sql"]["checkpoint"]["checkpoint_update"]["count"], 1)
        self.assertEqual(summary["measurements"]["helper"]["store_media_metrics_wall_seconds"]["count"], 1)
        self.assertEqual(summary["measurements"]["helper"]["non_sql_residual"]["count"], 1)
        self.assertEqual(summary["measurements"]["outer_transaction"]["outer_transaction_wall_seconds"]["count"], 1)
        self.assertEqual(summary["measurements"]["outer_transaction"]["outer_atomic_exit_seconds"]["count"], 1)
        rendered_logs = "\n".join(captured.output)
        self.assertNotIn(sql_secret, rendered_logs)
        self.assertNotIn(parameter_secret, rendered_logs)
        self.assertNotIn("SELECT %s", rendered_logs)

        media = InsightsMediaSnapshot.objects.get(provider_media_id="instrumentation-media")
        self.assertEqual(media.metrics["reach"]["value"], 17)
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id="instrumentation-media",
        )
        self.assertEqual(content_item.metrics["reach"]["value"], 17)

    def test_sql_timing_wrapper_preserves_fenced_rollback_when_helper_fails(self):
        from .sync_service import (
            _InsightsSqlTimingCollector,
            _fenced_stage_transaction,
            _store_media_metrics_with_timing,
            claim_stage_work,
        )

        media = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="instrumentation-rollback-media",
            api_version="v26.0",
            metrics={"reach": {"value": 3, "availability": "available"}},
        )
        content_item = InsightsContentSnapshotItem.objects.create(
            sync_state=self.state,
            provider_media_id=media.provider_media_id,
            api_version=self.state.api_version,
            metrics={"reach": {"value": 3, "availability": "available"}},
        )
        collector = _InsightsSqlTimingCollector()
        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)

        class RaiseAfterContentUpdate:
            def __call__(self, execute, sql, params, many, context):
                result = execute(sql, params, many, context)
                if collector._classify(sql) == "update_content":
                    raise RuntimeError("instrumentation rollback probe")
                return result

        with connection.execute_wrapper(collector), connection.execute_wrapper(RaiseAfterContentUpdate()):
            with self.assertRaisesRegex(RuntimeError, "instrumentation rollback probe"):
                with _fenced_stage_transaction(**claim, _timing_collector=collector) as (locked, _work):
                    locked.checkpoint = {"rollback_probe": True}
                    locked.items_discovered += 1
                    locked.items_processed += 1
                    locked.save(update_fields=(
                        "checkpoint", "items_discovered", "items_processed", "updated_at",
                    ))
                    _store_media_metrics_with_timing(
                        timing_collector=collector,
                        account=self.account,
                        media_id=media.provider_media_id,
                        metrics={"reach": {"value": 99, "availability": "available"}},
                        sync_state=locked,
                    )

        media.refresh_from_db()
        self.assertEqual(media.metrics["reach"]["value"], 3)
        content_item.refresh_from_db()
        self.assertEqual(content_item.metrics["reach"]["value"], 3)
        self.state.refresh_from_db()
        self.assertNotIn("rollback_probe", self.state.checkpoint)
        self.assertEqual(self.state.items_discovered, 0)
        self.assertEqual(self.state.items_processed, 0)
        helper_sql = collector.snapshot()["sql"]["helper"]
        self.assertEqual(helper_sql.get("savepoint_create", {}).get("count", 0), 0)
        self.assertEqual(helper_sql.get("savepoint_release", {}).get("count", 0), 0)

    def test_fence_uses_claim_state_id_and_rejects_mismatched_state(self):
        from .sync_service import (
            StaleInsightsWorkClaim,
            _InsightsSqlTimingCollector,
            _fenced_stage_transaction,
            claim_stage_work,
        )

        self.content_work.status = InsightsSyncWorkStatus.PUBLISHING
        self.content_work.save(update_fields=("status", "updated_at"))
        claim = claim_stage_work(
            work_id=self.content_work.id,
            generation=self.content_work.generation,
        )
        self.assertIsNotNone(claim)

        wrong_state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=self.since - timedelta(days=1),
            until=self.until,
            api_version="v26.0",
        )
        mismatched_claim = {**claim, "sync_state_id": str(wrong_state.id)}
        with self.assertRaises(StaleInsightsWorkClaim):
            with _fenced_stage_transaction(**mismatched_claim):
                self.fail("A claim with a mismatched state ID must not enter the fence")

        collector = _InsightsSqlTimingCollector()
        claim_without_state_id = {
            name: value for name, value in claim.items() if name != "sync_state_id"
        }
        with _fenced_stage_transaction(
            **claim_without_state_id, _timing_collector=collector,
        ) as (locked, _work):
            self.assertEqual(locked.id, self.state.id)
        self.assertEqual(
            collector.snapshot()["sql"]["fence_reference_lookup"]["select_sync_work"]["count"],
            1,
        )


class InstagramThreadedInsightsWorkflowTests(
    _InsightsSyncWorkflowTestFixtures, TransactionTestCase,
):
    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_thirty_five_instagram_items_complete_in_four_batches(self, graph_get):
        from .tasks import sync_instagram_content_batch_task

        first_page_ids = [f"batch-one-{number}" for number in range(25)]
        second_page_ids = [f"batch-two-{number}" for number in range(10)]
        graph_get.side_effect = [
            self.media_page(first_page_ids, next_cursor="page-two-cursor"),
            *[self.metrics_response(reach=number) for number in range(25)],
            self.media_page(second_page_ids),
            *[self.metrics_response(reach=number) for number in range(10)],
        ]
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.save(update_fields=("status", "updated_at"))

        task_kwargs = {
            "work_id": str(self.content_work.id),
            "generation": self.content_work.generation,
            "sync_state_id": str(self.state.id),
            "stage": "content",
            "dispatched_at": timezone.now().isoformat(),
            "batch_number": 1,
            "handoff_count": 0,
        }
        progress = []
        with patch.object(
            sync_instagram_content_batch_task,
            "apply_async",
            return_value=SimpleNamespace(id="instagram-continuation"),
        ) as continuation_dispatch:
            for _batch_index in range(4):
                result = sync_instagram_content_batch_task.run(**task_kwargs)
                self.state.refresh_from_db()
                progress.append((
                    self.state.items_processed,
                    self.state.checkpoint.get("offset", 0),
                    len(self.state.checkpoint.get("pending_media_ids", [])),
                    result.get("status"),
                    self.state.provider_cursor,
                ))
                if result.get("continue"):
                    task_kwargs = continuation_dispatch.call_args_list[-1].kwargs["kwargs"]

        self.assertEqual(continuation_dispatch.call_count, 3)
        self.assertEqual(len(progress), 4)
        self.assertEqual(progress[0][:3], (10, 10, 25))
        self.assertEqual(progress[1][:3], (20, 20, 25))
        self.assertEqual(progress[2][:3], (25, 0, 0))
        self.assertEqual(progress[2][4], "page-two-cursor")
        self.assertEqual(progress[3][0], 35)
        self.assertEqual(progress[3][3], InsightsSyncStatus.COMPLETE)
        self.state.refresh_from_db()
        self.assertEqual(self.state.checkpoint, {})
        self.assertEqual(self.state.items_processed, 35)
        self.assertEqual(graph_get.call_count, 37)

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_media_metrics_are_persisted_as_one_checkpointed_group(self, graph_get):
        media_ids = ["group-media-1", "group-media-2", "group-media-3"]
        graph_get.side_effect = [
            self.media_page(media_ids),
            self.metrics_response(reach=11),
            self.metrics_response(reach=22),
            self.metrics_response(reach=33),
        ]

        result = self._process_content_batch()

        self.state.refresh_from_db()
        self.assertEqual(result["status"], InsightsSyncStatus.COMPLETE)
        self.assertEqual(self.state.items_processed, 3)
        self.assertEqual(InsightsMediaSnapshot.objects.count(), 3)
        self.assertEqual(InsightsContentSnapshotItem.objects.filter(sync_state=self.state).count(), 3)
        self.assertEqual(
            list(InsightsMediaSnapshot.objects.order_by("provider_media_id").values_list(
                "metrics__reach__value", flat=True,
            )),
            [11, 22, 33],
        )

    @patch("apps.insights.sync_service._instagram_graph_get")
    def test_retryable_failure_commits_successful_prefix_and_leaves_failed_media_pending(self, graph_get):
        from .sync_service import _persist_media_page

        media_ids = ["success-before-retry", "rate-limited-media", "not-requested-media"]
        _persist_media_page(
            state=self.state, account=self.account, page=self.media_page(media_ids),
            since=self.since, until=self.until,
        )
        untouched_metrics_before = InsightsMediaSnapshot.objects.get(
            provider_media_id=media_ids[1],
        ).metrics
        self.state.checkpoint = {
            "pending_media_ids": media_ids, "offset": 0, "has_more": False,
            "pages_fetched": 1, "max_pages": 8,
        }
        self.state.items_discovered = len(media_ids)
        self.state.content_status = InsightsSyncStatus.SYNCING
        self.state.save()
        graph_get.side_effect = [
            self.metrics_response(reach=44),
            InstagramAPIError("rate limited", status_code=429, error_payload={"error": {"code": 4}}),
        ]

        result = self._process_content_batch()

        self.state.refresh_from_db()
        saved = InsightsMediaSnapshot.objects.get(provider_media_id=media_ids[0])
        untouched = InsightsMediaSnapshot.objects.get(provider_media_id=media_ids[1])
        self.assertTrue(result["retryable"])
        self.assertEqual(self.state.checkpoint["offset"], 1)
        self.assertEqual(self.state.items_processed, 1)
        self.assertEqual(saved.metrics["reach"]["value"], 44)
        self.assertEqual(untouched.metrics, untouched_metrics_before)
        self.assertEqual(untouched.metrics["reach"]["availability"], "unavailable")
        self.assertEqual(untouched.metrics["reach"]["reason"], "metric_not_returned")
        self.assertEqual(graph_get.call_count, 2)


class InsightsSqlTimingStandaloneTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="insights-db-timing@example.com",
            first_name="Timing Owner",
            password="password",
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-INS-DB-TIMING",
            name="Insights DB Timing Org",
            slug="insights-db-timing-org",
            industry="Retail",
            created_by=self.owner,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.INSTAGRAM,
            platform_account_id="ig-db-timing",
            username="ig-db-timing",
            status=SocialAccountStatus.CONNECTED,
            is_valid=True,
        )
        self.state = InsightsSyncState.objects.create(
            social_account=self.account,
            since=date(2026, 8, 27),
            until=date(2026, 9, 25),
            api_version="v26.0",
            account_status=InsightsSyncStatus.COMPLETE,
        )

    def test_standalone_helper_is_measured_without_a_nested_savepoint(self):
        from .sync_service import _InsightsSqlTimingCollector, _store_media_metrics_with_timing

        media = InsightsMediaSnapshot.objects.create(
            social_account=self.account,
            provider_media_id="standalone-instrumentation-media",
            api_version="v26.0",
            metrics={},
        )
        self.assertFalse(connection.in_atomic_block)
        collector = _InsightsSqlTimingCollector()
        with connection.execute_wrapper(collector):
            _store_media_metrics_with_timing(
                timing_collector=collector,
                account=self.account,
                media_id=media.provider_media_id,
                metrics={"reach": {"value": 24, "availability": "available"}},
                sync_state=self.state,
            )
        self.assertFalse(connection.in_atomic_block)
        summary = collector.snapshot()
        helper_sql = summary["sql"]["helper"]
        self.assertEqual(helper_sql.get("savepoint_create", {}).get("count", 0), 0)
        self.assertEqual(helper_sql.get("savepoint_release", {}).get("count", 0), 0)
        self.assertEqual(helper_sql["update_media"]["count"], 1)
        self.assertEqual(helper_sql["insert_content"]["count"], 1)
        media.refresh_from_db()
        self.assertEqual(media.metrics["reach"]["value"], 24)
        content_item = InsightsContentSnapshotItem.objects.get(
            sync_state=self.state,
            provider_media_id=media.provider_media_id,
        )
        self.assertEqual(content_item.metrics["reach"]["value"], 24)

class InsightsAPIAccessTests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="insights-owner@example.com",
            first_name="Insights Owner",
            password="password",
        )
        self.other_user = User.objects.create_user(
            email="insights-other@example.com",
            first_name="Other User",
            password="password",
        )
        self.organization = self.create_organization(
            "ORG-INSIGHTS-OWNER", "Insights Owner Org", self.owner,
        )
        self.other_organization = self.create_organization(
            "ORG-INSIGHTS-OTHER", "Insights Other Org", self.other_user,
        )
        self.account = self.create_account(
            self.organization,
            name="Owner Instagram",
            platform=SocialPlatform.INSTAGRAM,
        )
        self.foreign_account = self.create_account(
            self.other_organization,
            name="Other Facebook",
            platform=SocialPlatform.FACEBOOK,
        )
        self.accounts_url = reverse(
            "insights-organization-account-list",
            kwargs={"organization_id": self.organization.organization_id},
        )
        self.data_url = reverse(
            "insights-account-data",
            kwargs={
                "organization_id": self.organization.organization_id,
                "social_account_id": self.account.id,
            },
        )

    @staticmethod
    def create_organization(organization_id, name, owner):
        return Organization.objects.create(
            organization_id=organization_id,
            name=name,
            slug=organization_id.lower(),
            industry="Retail",
            created_by=owner,
        )

    @staticmethod
    def create_account(organization, *, name, platform, **overrides):
        values = {
            "organization": organization,
            "platform": platform,
            "platform_account_id": f"provider-{name.lower().replace(' ', '-')}",
            "account_name": name,
            "status": SocialAccountStatus.CONNECTED,
            "is_valid": True,
        }
        values.update(overrides)
        return SocialAccount.objects.create(**values)

    def test_insights_endpoints_require_authentication(self):
        for url in (
            reverse("insights-organization-list"),
            self.accounts_url,
            self.data_url,
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 401)

    def test_organization_discovery_returns_only_owned_organizations(self):
        self.client.force_authenticate(self.owner)

        response = self.client.get(reverse("insights-organization-list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data["data"]],
            [self.organization.organization_id],
        )

    def test_account_discovery_returns_connected_valid_accounts_and_filters_platform(self):
        self.client.force_authenticate(self.owner)
        facebook_account = self.create_account(
            self.organization,
            name="Owner Facebook",
            platform=SocialPlatform.FACEBOOK,
        )
        self.create_account(
            self.organization,
            name="Disconnected Instagram",
            platform=SocialPlatform.INSTAGRAM,
            status=SocialAccountStatus.DISCONNECTED,
        )
        self.create_account(
            self.organization,
            name="Invalid Instagram",
            platform=SocialPlatform.INSTAGRAM,
            is_valid=False,
        )

        response = self.client.get(self.accounts_url, {"platform": "INSTAGRAM"})

        self.assertEqual(response.status_code, 200)
        accounts = response.data["data"]
        self.assertEqual(len(accounts), 1)
        self.assertEqual(str(accounts[0]["id"]), str(self.account.id))
        self.assertNotEqual(str(accounts[0]["id"]), str(facebook_account.id))

    def test_account_data_contract_is_scoped_to_selected_account(self):
        self.client.force_authenticate(self.owner)

        response = self.client.get(self.data_url)

        self.assertEqual(response.status_code, 200)
        payload = response.data["data"]
        self.assertEqual(str(payload["account"]["id"]), str(self.account.id))
        self.assertEqual(payload["account"]["platform"], SocialPlatform.INSTAGRAM)
        self.assertEqual(payload["filters"]["organization_id"], self.organization.organization_id)
        self.assertEqual(payload["metrics"]["followers"]["reason"], "invalid_credential")
        self.assertEqual(payload["follower_growth"]["availability"], "unavailable")
        self.assertEqual(
            payload["account_performance"]["metrics"]["followers"]["reason"],
            "invalid_credential",
        )
        self.assertEqual(payload["content_performance"]["results"], [])

    def test_account_from_different_organization_is_not_selectable(self):
        self.client.force_authenticate(self.owner)
        url = reverse(
            "insights-account-data",
            kwargs={
                "organization_id": self.organization.organization_id,
                "social_account_id": self.foreign_account.id,
            },
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_user_cannot_discover_accounts_for_another_users_organization(self):
        self.client.force_authenticate(self.owner)
        url = reverse(
            "insights-organization-account-list",
            kwargs={"organization_id": self.other_organization.organization_id},
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_disconnected_and_invalid_accounts_are_not_selectable(self):
        self.client.force_authenticate(self.owner)
        disconnected = self.create_account(
            self.organization,
            name="Disconnected Account",
            platform=SocialPlatform.INSTAGRAM,
            status=SocialAccountStatus.DISCONNECTED,
        )
        invalid = self.create_account(
            self.organization,
            name="Invalid Account",
            platform=SocialPlatform.INSTAGRAM,
            is_valid=False,
        )

        for account in (disconnected, invalid):
            url = reverse(
                "insights-account-data",
                kwargs={
                    "organization_id": self.organization.organization_id,
                    "social_account_id": account.id,
                },
            )
            with self.subTest(account=account.account_name):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_unknown_platform_filter_is_rejected(self):
        self.client.force_authenticate(self.owner)

        response = self.client.get(self.accounts_url, {"platform": "unknown"})

        self.assertEqual(response.status_code, 400)

    def test_account_data_rejects_invalid_and_future_date_ranges(self):
        self.client.force_authenticate(self.owner)
        today = timezone.localdate()
        for params in (
            {"since": today.isoformat(), "until": (today - timedelta(days=1)).isoformat()},
            {"since": today.isoformat(), "until": (today + timedelta(days=1)).isoformat()},
            {"since": (today - timedelta(days=90)).isoformat(), "until": today.isoformat()},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(self.data_url, params).status_code, 400)


class InsightsProviderTests(SimpleTestCase):
    since = date(2026, 9, 1)
    until = date(2026, 9, 25)

    @staticmethod
    def account(platform, account_id="provider-account"):
        return SimpleNamespace(
            id=f"local-{account_id}",
            platform=platform,
            platform_account_id=account_id,
            organization=SimpleNamespace(organization_id="ORG-OWNER"),
        )

    @patch(
        "apps.integrations.meta.client.requests.get",
        side_effect=requests.ConnectionError(
            "Request URL contained access_token=SECRET_ACCESS_TOKEN"
        ),
    )
    def test_meta_get_transport_failure_does_not_log_access_token(self, _get):
        with self.assertLogs("apps.integrations.meta.client", level="ERROR") as captured:
            with self.assertRaises(MetaAPIError):
                MetaAPIClient().get(
                    "/page-id",
                    access_token="SECRET_ACCESS_TOKEN",
                )

        self.assertNotIn("SECRET_ACCESS_TOKEN", "\n".join(captured.output))

    @patch("apps.insights.providers._resolve_instagram_token", return_value="test-ig-token")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_instagram_fetches_account_native_media_and_normalizes_available_metrics(
        self, client_class, _resolve_token,
    ):
        client = client_class.return_value
        client.graph_get.side_effect = [
            {"id": "ig-1", "username": "sample", "name": "Sample", "followers_count": 42, "media_count": 2},
            {"data": [
                {"name": "reach", "total_value": {"value": 100}},
                {"name": "views", "total_value": {"value": 180}},
                {"name": "total_interactions", "total_value": {"value": 25}},
                {"name": "accounts_engaged", "total_value": {"value": 18}},
            ]},
            {"data": [{"name": "follows_and_unfollows", "total_value": {"value": {"follows": 5, "unfollows": 2}}}]},
            {"data": [{
                "id": "ig-media-1",
                "caption": "Native Instagram post",
                "media_type": "IMAGE",
                "permalink": "https://instagram.example/p/1",
                "timestamp": "2026-09-10T12:00:00+0000",
                "like_count": 17,
                "comments_count": 3,
            }, {
                "id": "ig-media-2",
                "caption": "Native Instagram post without interactions metric",
                "media_type": "VIDEO",
                "permalink": "https://instagram.example/p/2",
                "timestamp": "2026-09-11T12:00:00+0000",
                "like_count": 1,
                "comments_count": 0,
            }], "paging": {}},
            {"data": [
                {"name": "reach", "values": [{"value": 40}]},
                {"name": "views", "values": [{"value": 70}]},
                {"name": "shares", "values": [{"value": 4}]},
                {"name": "saved", "values": [{"value": 3}]},
                {"name": "total_interactions", "values": [{"value": 1}]},
            ]},
            {"data": [
                {"name": "reach", "values": [{"value": 5}]},
                {"name": "views", "values": [{"value": 8}]},
                {"name": "shares", "values": [{"value": 0}]},
                {"name": "saved", "values": [{"value": 0}]},
            ]},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.INSTAGRAM, "ig-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(client.graph_get.call_count, 6)
        args, kwargs = client.graph_get.call_args_list[3]
        self.assertEqual(args[0], "ig-1/media")
        self.assertEqual(kwargs["params"]["limit"], CONTENT_PAGE_SIZE)
        self.assertEqual(data["content_performance"]["results"][0]["content_id"], "ig-media-1")
        item_metrics = data["content_performance"]["results"][0]["metrics"]
        self.assertEqual(item_metrics["likes"]["value"], 17)
        self.assertEqual(item_metrics["comments"]["value"], 3)
        self.assertEqual(item_metrics["reach"]["value"], 40)
        self.assertEqual(item_metrics["shares"]["value"], 4)
        self.assertEqual(item_metrics["saves"]["value"], 3)
        self.assertEqual(item_metrics["engagement"]["value"], 1)
        self.assertEqual(item_metrics["engagement"]["provider_metric"], "total_interactions")
        self.assertEqual(item_metrics["engagement"]["availability"], "available")
        engagement_request = client.graph_get.call_args_list[4].kwargs["params"]["metric"]
        self.assertIn("total_interactions", engagement_request.split(","))
        missing_engagement = data["content_performance"]["results"][1]["metrics"]["engagement"]
        self.assertIsNone(missing_engagement["value"])
        self.assertEqual(missing_engagement["availability"], "unavailable")
        self.assertEqual(missing_engagement["reason"], "metric_not_returned")
        self.assertEqual(
            data["provider_metadata"]["provider_account_id"],
            "ig-1",
        )
        self.assertEqual(
            data["content_performance"]["results"][0]["field_availability"]["permalink"],
            "available",
        )
        self.assertEqual(data["metrics"]["reach"]["value"], 100)
        self.assertEqual(data["metrics"]["views"]["value"], 180)
        self.assertEqual(data["metrics"]["engagement"]["value"], 25)
        self.assertEqual(data["follower_growth"]["change"]["value"], 3)
        self.assertEqual(data["metrics"]["impressions"]["availability"], "not_supported")
        self.assertEqual(item_metrics["likes"]["source"], "instagram")
        self.assertEqual(data["follower_growth"]["availability"], "available")

    @patch("apps.insights.providers._resolve_facebook_token", return_value="test-fb-token")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_facebook_fetches_page_insights_and_native_posts(self, client_class, _resolve_token):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page", "followers_count": 1234},
            {"data": [
                {"name": "page_follows", "period": "day", "values": [
                    {"value": 500, "end_time": "2026-08-26T07:00:00+0000"},
                    {"value": 1200, "end_time": "2026-09-01T07:00:00+0000"},
                    {"value": 1234, "end_time": "2026-09-25T07:00:00+0000"},
                    {"value": 1500, "end_time": "2026-09-26T07:00:00+0000"},
                ]},
                {"name": "page_post_engagements", "period": "day", "values": [
                    {"value": 25, "end_time": "2026-09-25T07:00:00+0000"},
                ]},
                {"name": "page_media_view", "period": "day", "values": [
                    {"value": 800, "end_time": "2026-09-25T07:00:00+0000"},
                ]},
                {"name": "page_total_media_view_unique", "period": "day", "values": [
                    {"value": 500, "end_time": "2026-09-25T07:00:00+0000"},
                ]},
            ]},
            {"data": [{
                "id": "fb-post-1",
                "message": "Native Page post",
                "created_time": "2026-09-10T12:00:00+0000",
                "permalink_url": "https://facebook.example/posts/1",
                "shares": {"count": 4},
                "comments": {"summary": {"total_count": 2}},
                "reactions": {"summary": {"total_count": 8}},
            }]},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(client.get.call_count, 3)
        insights_call = client.get.call_args_list[1]
        self.assertEqual(insights_call.args[0], "/page-1/insights")
        self.assertEqual(insights_call.kwargs["params"]["since"], "2026-09-01")
        self.assertEqual(insights_call.kwargs["params"]["until"], "2026-09-25")
        self.assertEqual(data["metrics"]["media_views"]["value"], 800)
        self.assertEqual(data["metrics"]["media_views"]["availability"], "available")
        self.assertEqual(data["metrics"]["unique_media_views"]["value"], 500)
        self.assertEqual(data["metrics"]["reach"]["availability"], "not_supported")
        self.assertEqual(data["metrics"]["impressions"]["availability"], "not_supported")
        self.assertEqual(data["follower_growth"]["change"]["value"], 34)
        self.assertEqual(data["follower_growth"]["points"][0]["date"], "2026-09-01")
        self.assertEqual(data["follower_growth"]["points"][-1]["date"], "2026-09-25")
        self.assertEqual(data["content_performance"]["results"][0]["content_id"], "fb-post-1")
        self.assertEqual(data["provider_metadata"]["account_name"], "Page")
        self.assertEqual(data["provider_metadata"]["provider_account_id"], "page-1")
        self.assertEqual(data["content_performance"]["results"][0]["metrics"]["reactions"]["value"], 8)

    @patch("apps.insights.providers._resolve_facebook_token", return_value="test-fb-token")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_unsupported_metric_is_not_reported_as_zero(self, client_class, _resolve_token):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page"},
            MetaAPIError(
                "Provider response contains private details.",
                status_code=400,
                error_payload={"error": {"code": 100, "message": "Unsupported metric requested."}},
            ),
            {"data": []},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(data["metrics"]["media_views"]["availability"], "not_supported")
        self.assertIsNone(data["metrics"]["media_views"]["value"])

    @patch("apps.insights.providers._resolve_instagram_token", return_value="test-ig-token")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_missing_instagram_insights_permission_is_structured(self, client_class, _resolve_token):
        client_class.return_value.graph_get.side_effect = [
            {"id": "provider-account", "username": "sample", "followers_count": 42},
            InstagramAPIError(
                "Permission unavailable.",
                status_code=403,
                error_payload={"error": {"code": 10, "message": "Application does not have permission."}},
            ),
            {"data": [], "paging": {}},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.INSTAGRAM),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(data["account_performance"]["availability"], "available")
        self.assertEqual(
            data["metrics"]["reach"]["reason"],
            "instagram_business_manage_insights",
        )
        self.assertEqual(data["metrics"]["reach"]["label"], "Reach")
        self.assertEqual(data["metrics"]["reach"]["provider_metric"], "reach")
        self.assertEqual(data["metrics"]["views"]["availability"], "permission_required")
        self.assertEqual(data["metrics"]["impressions"]["availability"], "not_supported")
        self.assertEqual(client_class.return_value.graph_get.call_count, 3)

    @patch("apps.insights.providers._resolve_instagram_token", return_value="test-ig-token")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_instagram_date_filtering_is_inclusive_and_local_for_native_media(
        self, client_class, _resolve_token,
    ):
        client = client_class.return_value
        client.graph_get.side_effect = [
            {"id": "provider-account", "username": "sample", "followers_count": 42},
            {"data": [
                {"name": "reach", "total_value": {"value": 20}},
                {"name": "views", "total_value": {"value": 30}},
                {"name": "total_interactions", "total_value": {"value": 4}},
                {"name": "accounts_engaged", "total_value": {"value": 3}},
            ]},
            {"data": []},
            {"data": [
                {"id": "before", "media_type": "IMAGE", "timestamp": "2026-08-31T23:59:59+0000"},
                {"id": "inside-start", "media_type": "IMAGE", "timestamp": "2026-09-01T00:00:00+0000"},
                {"id": "inside-end", "media_type": "VIDEO", "timestamp": "2026-09-25T23:59:59+0000"},
                {"id": "after", "media_type": "VIDEO", "timestamp": "2026-09-26T00:00:00+0000"},
            ], "paging": {}},
            {"data": [{"name": "reach", "values": [{"value": 1}]}]},
            {"data": [{"name": "reach", "values": [{"value": 2}]}]},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.INSTAGRAM),
            since=date(2026, 9, 1),
            until=date(2026, 9, 25),
        )

        self.assertEqual(
            [item["content_id"] for item in data["content_performance"]["results"]],
            ["inside-start", "inside-end"],
        )
        self.assertEqual(client.graph_get.call_args_list[1].kwargs["params"]["since"], "2026-09-01")
        self.assertEqual(client.graph_get.call_args_list[1].kwargs["params"]["until"], "2026-09-25")

    @patch("apps.insights.providers._resolve_facebook_token", return_value="test-fb-token")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_provider_errors_are_normalized(self, client_class, _resolve_token):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page"},
            MetaAPIError(
                "Temporary provider outage.",
                status_code=503,
                error_payload={"error": {"code": 999, "message": "Temporary outage."}},
            ),
            {"data": []},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(data["metrics"]["engagement"]["availability"], "provider_error")
        self.assertEqual(data["metrics"]["engagement"]["reason"], "provider_temporary_error")

    @patch("apps.insights.providers._resolve_facebook_token", return_value="test-fb-token")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_facebook_post_content_permission_is_explicit(self, client_class, _resolve_token):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page", "followers_count": 10},
            {"data": [
                {"name": "page_follows", "period": "day", "values": [
                    {"value": 10, "end_time": "2026-09-25T07:00:00+0000"},
                ]},
            ]},
            MetaAPIError(
                "Page read permission required.",
                status_code=403,
                error_payload={"error": {"code": 200, "message": "Permissions error: access denied."}},
            ),
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(data["content_performance"]["availability"], "permission_required")
        self.assertEqual(data["content_performance"]["reason"], "pages_read_engagement")
        self.assertEqual(data["content_performance"]["results"], [])

    @patch("apps.insights.providers._resolve_facebook_token", return_value="test-fb-token")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_facebook_content_date_filter_and_pagination_are_bounded(
        self, client_class, _resolve_token,
    ):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page", "followers_count": 10},
            {"data": []},
            {"data": [
                {"id": "old", "created_time": "2026-08-31T12:00:00+0000"},
                {"id": "inside-one", "created_time": "2026-09-02T12:00:00+0000", "message": "One"},
            ], "paging": {"next": "https://provider.invalid/?after=page-1", "cursors": {"after": "page-1"}}},
            {"data": [
                {"id": "inside-two", "created_time": "2026-09-20T12:00:00+0000", "message": "Two"},
                {"id": "future", "created_time": "2026-09-26T12:00:00+0000"},
            ], "paging": {"next": "https://provider.invalid/?after=page-2", "cursors": {"after": "page-2"}}},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(client.get.call_count, MAX_CONTENT_PAGES_PER_REQUEST + 2)
        self.assertEqual(
            [item["content_id"] for item in data["content_performance"]["results"]],
            ["inside-one", "inside-two"],
        )
        self.assertTrue(data["content_performance"]["next"])
        self.assertEqual(client.get.call_args_list[2].kwargs["params"]["limit"], CONTENT_PAGE_SIZE)
        self.assertEqual(client.get.call_args_list[3].kwargs["params"]["after"], "page-1")

    @patch("apps.insights.providers._resolve_instagram_token", side_effect=InstagramIntegrationError("secret token value"))
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_invalid_instagram_credential_does_not_call_provider(self, client_class, _resolve_token):
        data = fetch_provider_insights(
            account=self.account(SocialPlatform.INSTAGRAM),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(data["content_performance"]["availability"], "unavailable")
        self.assertEqual(data["content_performance"]["reason"], "invalid_credential")
        client_class.return_value.graph_get.assert_not_called()

    @patch("apps.insights.providers._resolve_instagram_token", return_value="test-ig-token")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_cursor_is_bound_to_the_selected_account(self, client_class, _resolve_token):
        first_account = self.account(SocialPlatform.INSTAGRAM, "ig-1")
        other_account = self.account(SocialPlatform.INSTAGRAM, "ig-2")
        cursor = _make_content_cursor(
            after="provider-cursor",
            account=other_account,
            since=self.since,
            until=self.until,
        )

        with self.assertRaises(ValidationError):
            fetch_provider_insights(
                account=first_account,
                since=self.since,
                until=self.until,
                cursor=cursor,
            )
        client_class.return_value.graph_get.assert_not_called()

    @patch("apps.insights.providers._resolve_instagram_token", return_value="VERY_SECRET_TOKEN")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_content_pagination_is_bounded_and_cursor_does_not_contain_token(
        self, client_class, _resolve_token,
    ):
        client = client_class.return_value
        client.graph_get.side_effect = [
            {"id": "provider-account", "username": "sample", "followers_count": 42},
            {"data": [
                {"name": "reach", "total_value": {"value": 0}},
                {"name": "views", "total_value": {"value": 0}},
                {"name": "total_interactions", "total_value": {"value": 0}},
                {"name": "accounts_engaged", "total_value": {"value": 0}},
            ]},
            {"data": []},
            {"data": [], "paging": {"next": "https://provider.invalid/?after=cursor-1", "cursors": {"after": "cursor-1"}}},
            {"data": [], "paging": {"next": "https://provider.invalid/?after=cursor-2", "cursors": {"after": "cursor-2"}}},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.INSTAGRAM),
            since=self.since,
            until=self.until,
        )

        self.assertEqual(client.graph_get.call_count, MAX_CONTENT_PAGES_PER_REQUEST + 3)
        self.assertEqual(data["content_performance"]["next"] is not None, True)
        self.assertNotIn("VERY_SECRET_TOKEN", data["content_performance"]["next"])
        self.assertEqual(client.graph_get.call_args_list[4].kwargs["params"]["after"], "cursor-1")

    @patch("apps.insights.providers._resolve_facebook_token", return_value="SECRET_ACCESS_TOKEN")
    @patch("apps.insights.providers.MetaAPIClient")
    def test_error_payload_secrets_are_not_returned(self, client_class, _resolve_token):
        client = client_class.return_value
        client.get.side_effect = [
            {"id": "page-1", "name": "Page"},
            MetaAPIError(
                "SECRET_ACCESS_TOKEN leaked in provider message",
                status_code=503,
                error_payload={"error": {"code": 999, "message": "SECRET_ACCESS_TOKEN"}},
            ),
            {"data": []},
        ]

        data = fetch_provider_insights(
            account=self.account(SocialPlatform.FACEBOOK, "page-1"),
            since=self.since,
            until=self.until,
        )

        self.assertNotIn("SECRET_ACCESS_TOKEN", json.dumps(data))

    @patch("apps.insights.providers._resolve_instagram_token", return_value="VERY_SECRET_TOKEN")
    @patch("apps.insights.providers.InstagramAPIClient")
    def test_instagram_transport_errors_are_redacted_and_not_logged(
        self, client_class, _resolve_token,
    ):
        client = client_class.return_value
        client.graph_get.side_effect = [
            {"id": "ig-1", "username": "sample", "followers_count": 42},
            {"data": [
                {"name": "reach", "total_value": {"value": 10}},
                {"name": "views", "total_value": {"value": 20}},
                {"name": "total_interactions", "total_value": {"value": 3}},
                {"name": "accounts_engaged", "total_value": {"value": 2}},
            ]},
            {"data": []},
            requests.ConnectionError(
                "Request to graph.instagram.com failed with access_token=VERY_SECRET_TOKEN"
            ),
        ]

        with self.assertNoLogs("apps.insights.providers", level="WARNING"):
            data = fetch_provider_insights(
                account=self.account(SocialPlatform.INSTAGRAM, "ig-1"),
                since=self.since,
                until=self.until,
            )

        self.assertEqual(data["content_performance"]["availability"], "provider_error")
        self.assertNotIn("VERY_SECRET_TOKEN", json.dumps(data))


class InsightsBoundedRequestConcurrencyTests(SimpleTestCase):
    class RedisFake:
        def __init__(self):
            self.lock = threading.Lock()
            self.slots = {}
            self.global_max = 0
            self.account_max = {}
            self.renew_count = 0

        def eval(self, script, key_count, global_key, account_key, *arguments):
            from .request_concurrency import _RELEASE_SCRIPT, _RENEW_SCRIPT

            with self.lock:
                now = time.monotonic()
                self.slots.setdefault(global_key, {})
                self.slots.setdefault(account_key, {})
                for key in (global_key, account_key):
                    self.slots[key] = {
                        token: expiry for token, expiry in self.slots[key].items()
                        if expiry > now
                    }
                if script == _RELEASE_SCRIPT:
                    token = arguments[0]
                    self.slots[global_key].pop(token, None)
                    self.slots[account_key].pop(token, None)
                    return 1
                if script == _RENEW_SCRIPT:
                    token, lease_ms = arguments
                    if token not in self.slots[global_key] or token not in self.slots[account_key]:
                        return 0
                    expiry = now + int(lease_ms) / 1000
                    self.slots[global_key][token] = expiry
                    self.slots[account_key][token] = expiry
                    self.renew_count += 1
                    return 1
                lease_ms, global_limit, account_limit, token = arguments
                if (
                    len(self.slots[global_key]) >= int(global_limit)
                    or len(self.slots[account_key]) >= int(account_limit)
                ):
                    return 0
                expiry = now + int(lease_ms) / 1000
                self.slots[global_key][token] = expiry
                self.slots[account_key][token] = expiry
                self.global_max = max(self.global_max, len(self.slots[global_key]))
                self.account_max[account_key] = max(
                    self.account_max.get(account_key, 0), len(self.slots[account_key]),
                )
                return [1, len(self.slots[global_key]), len(self.slots[account_key])]

    class PermitRegistry:
        def __init__(self, global_limit=4, account_limit=2):
            self.condition = threading.Condition()
            self.global_limit = global_limit
            self.account_limit = account_limit
            self.global_active = 0
            self.account_active = {}
            self.global_max = 0
            self.account_max = {}
            self.release_count = 0
            self.waiting_event = threading.Event()

        @contextmanager
        def permit(self, account_id, *, lease_group=None, cancel_event=None):
            from .request_concurrency import InsightsRequestCancelled

            account_id = str(account_id)
            with self.condition:
                while (
                    self.global_active >= self.global_limit
                    or self.account_active.get(account_id, 0) >= self.account_limit
                ):
                    self.waiting_event.set()
                    if cancel_event is not None and cancel_event.is_set():
                        raise InsightsRequestCancelled("cancelled in permit queue")
                    self.condition.wait(timeout=1)
                if cancel_event is not None and cancel_event.is_set():
                    raise InsightsRequestCancelled("cancelled before permit use")
                self.global_active += 1
                self.account_active[account_id] = self.account_active.get(account_id, 0) + 1
                self.global_max = max(self.global_max, self.global_active)
                self.account_max[account_id] = max(
                    self.account_max.get(account_id, 0), self.account_active[account_id],
                )
                self.condition.notify_all()
                stats = {
                    "global_in_flight": self.global_active,
                    "account_in_flight": self.account_active[account_id],
                }
            try:
                yield stats
            finally:
                with self.condition:
                    self.global_active -= 1
                    self.account_active[account_id] -= 1
                    self.release_count += 1
                    self.condition.notify_all()

    def _run(self, *, account_id, jobs, fetch):
        from .sync_service import _run_bounded_insights_requests

        def fetch_with_admission(position, media_id, before_send):
            if not before_send():
                from .request_concurrency import InsightsRequestCancelled
                raise InsightsRequestCancelled("cancelled before provider call")
            return fetch(position, media_id)

        with patch("apps.insights.sync_service.heartbeat_stage_work"):
            return _run_bounded_insights_requests(
                jobs=jobs,
                account=SimpleNamespace(id=account_id),
                claim={
                    "sync_state_id": "sync-test", "work_id": "work-test",
                    "generation": 1, "claim_token": "claim-test",
                    "provider_retry_count": 0,
                },
                provider="instagram",
                fetch_one=fetch_with_admission,
            )

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=4,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_global_and_per_account_caps_hold_across_two_worker_groups(self):
        from concurrent.futures import ThreadPoolExecutor

        registry = self.PermitRegistry(global_limit=4, account_limit=2)

        def fetch(position, media_id):
            time.sleep(0.025)
            return {"metrics": {"source_id": media_id}, "response_status": 200}

        with patch(
            "apps.insights.sync_service.insights_request_permit", registry.permit,
        ), ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self._run, account_id="acct-a", jobs=[(i, f"a-{i}") for i in range(6)], fetch=fetch)
            second = workers.submit(self._run, account_id="acct-b", jobs=[(i, f"b-{i}") for i in range(6)], fetch=fetch)
            first_results, first_max = first.result()
            second_results, second_max = second.result()

        self.assertEqual(len(first_results), 6)
        self.assertEqual(len(second_results), 6)
        self.assertLessEqual(registry.global_max, 4)
        self.assertLessEqual(max(registry.account_max.values()), 2)
        self.assertEqual(registry.global_max, 4)
        self.assertTrue(all(result["metrics"]["source_id"] == result["media_id"] for result in first_results + second_results))
        self.assertTrue(first_max <= 4 and second_max <= 4)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=2,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_out_of_order_responses_preserve_media_mapping_and_duplicates_fetch_once(self):
        registry = self.PermitRegistry(global_limit=2, account_limit=2)
        calls = []

        def fetch(position, media_id):
            calls.append(media_id)
            time.sleep(0.03 if media_id == "slow" else 0.001)
            return {"metrics": {"source_id": media_id}, "response_status": 200}

        with patch("apps.insights.sync_service.insights_request_permit", registry.permit):
            results, _ = self._run(
                account_id="acct-a",
                jobs=[(0, "slow"), (1, "fast"), (2, "fast")],
                fetch=fetch,
            )

        self.assertEqual([result["media_id"] for result in results], ["slow", "fast", "fast"])
        self.assertEqual([result["metrics"]["source_id"] for result in results], ["slow", "fast", "fast"])
        self.assertEqual(calls.count("fast"), 1)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=2,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_rate_limit_stops_new_submissions_but_waits_for_started_calls(self):
        registry = self.PermitRegistry(global_limit=2, account_limit=2)
        calls = []
        second_started = threading.Event()

        def fetch(position, media_id):
            calls.append(position)
            if position == 0:
                self.assertTrue(second_started.wait(timeout=2))
                raise MetaAPIError("limited", status_code=429)
            second_started.set()
            time.sleep(0.03)
            return {"metrics": {"source_id": media_id}, "response_status": 200}

        with patch("apps.insights.sync_service.insights_request_permit", registry.permit):
            results, _ = self._run(
                account_id="acct-a",
                jobs=[(index, f"media-{index}") for index in range(8)],
                fetch=fetch,
            )

        self.assertCountEqual(calls, [0, 1])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["reason"], "rate_limited")

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=2,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_waiting_permit_request_is_cancelled_after_429_and_all_permits_release(self):
        from concurrent.futures import ThreadPoolExecutor

        registry = self.PermitRegistry(global_limit=1, account_limit=2)
        provider_calls = []
        second_in_flight = threading.Event()

        def fetch(position, media_id):
            provider_calls.append(position)
            if position == 0:
                self.assertTrue(registry.waiting_event.wait(timeout=2))
                raise MetaAPIError("limited", status_code=429)
            second_in_flight.set()
            time.sleep(0.04)
            return {"metrics": {"source_id": media_id}, "response_status": 200}

        with (
            patch("apps.insights.sync_service.insights_request_permit", registry.permit),
            patch("apps.insights.sync_service.heartbeat_stage_work"),
        ):
            results, _ = self._run(
                account_id="acct-a",
                jobs=[(0, "limited"), (1, "must-not-send")],
                fetch=fetch,
            )

        self.assertCountEqual(provider_calls, [0])
        self.assertFalse(second_in_flight.is_set())
        self.assertEqual(registry.global_active, 0)
        self.assertEqual(registry.release_count, 1)
        self.assertEqual(results[0]["reason"], "rate_limited")
        self.assertTrue(results[1]["cancelled_before_send"])

    def test_instagram_rechecks_cancellation_after_existing_pacer_wait(self):
        from .request_concurrency import InsightsRequestCancelled
        from .sync_service import _LeaseHeartbeatCoordinator, _new_instagram_insights_request_client

        stopped = threading.Event()
        sent = []
        underlying = SimpleNamespace()

        def pace():
            stopped.set()

        def graph_get(*args, **kwargs):
            underlying._pace_graph_request()
            sent.append(True)
            return {"ok": True}

        underlying._pace_graph_request = pace
        underlying.graph_get = graph_get
        heartbeat = _LeaseHeartbeatCoordinator({
            "work_id": "work", "generation": 1, "claim_token": "claim",
        })
        with (
            patch("apps.insights.sync_service.InstagramAPIClient", return_value=underlying),
            patch("apps.insights.sync_service.heartbeat_stage_work"),
        ):
            client = _new_instagram_insights_request_client(
                claim={"work_id": "work", "generation": 1, "claim_token": "claim"},
                heartbeat=heartbeat,
                before_send=lambda: not stopped.is_set(),
            )
            with self.assertRaises(InsightsRequestCancelled):
                client.graph_get("media/insights", access_token="safe")

        self.assertEqual(sent, [])

    def test_first_retryable_facebook_failure_is_selected_in_source_order(self):
        from .sync_service import _first_retryable_request_result

        results = [
            {"position": 0, "media_id": "good-0", "error": None},
            {"position": 1, "media_id": "failed-1", "error": object(), "reason": "rate_limited"},
            {"position": 2, "media_id": "good-2", "error": None},
            {"position": 3, "media_id": "failed-3", "error": object(), "reason": "provider_temporary_error"},
        ]

        selected = _first_retryable_request_result(results)
        self.assertEqual((selected["position"], selected["media_id"]), (1, "failed-1"))

    def test_facebook_retry_exhaustion_advances_only_current_failed_item(self):
        from .sync_service import (
            _checkpoint_record_completed_offsets,
            _first_retryable_request_result,
        )

        request_results = [
            {"position": 0, "media_id": "good-0", "error": None},
            {"position": 1, "media_id": "failed-1", "error": object(), "reason": "rate_limited"},
            {"position": 2, "media_id": "good-2", "error": None},
            {"position": 3, "media_id": "failed-3", "error": object(), "reason": "provider_temporary_error"},
            {"position": 4, "media_id": "good-4", "error": None},
        ]
        self.assertEqual(_first_retryable_request_result(request_results)["media_id"], "failed-1")
        checkpoint = {"offset": 0, "completed_offsets": []}
        # Earlier success and out-of-order later successes are durably recorded;
        # failures at positions 1 and 3 remain unmarked.
        _checkpoint_record_completed_offsets(checkpoint, [0, 2, 4])
        self.assertEqual(checkpoint, {"offset": 1, "completed_offsets": [2, 4]})

        # Existing Facebook retry exhaustion finalizes position 1, then consumes
        # the already-persisted position 2 without skipping position 3.
        checkpoint["offset"] += 1
        _checkpoint_record_completed_offsets(checkpoint, ())
        self.assertEqual(checkpoint, {"offset": 3, "completed_offsets": [4]})
        remaining_failures = [item for item in request_results if item["position"] >= checkpoint["offset"]]
        self.assertEqual(_first_retryable_request_result(remaining_failures)["media_id"], "failed-3")
        _checkpoint_record_completed_offsets(checkpoint, [3])
        self.assertEqual(checkpoint, {"offset": 5, "completed_offsets": []})

    def test_checkpoint_advances_only_through_contiguous_durable_results(self):
        from .sync_service import _checkpoint_record_completed_offsets

        checkpoint = {"offset": 2, "completed_offsets": []}
        _checkpoint_record_completed_offsets(checkpoint, [4, 3])
        self.assertEqual(checkpoint, {"offset": 2, "completed_offsets": [3, 4]})

        _checkpoint_record_completed_offsets(checkpoint, [2])
        self.assertEqual(checkpoint, {"offset": 5, "completed_offsets": []})

    def test_existing_instagram_and_facebook_batch_sizes_are_unchanged(self):
        from .sync_service import CONTENT_INSIGHTS_BATCH_SIZE, INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE

        self.assertEqual(INSTAGRAM_CONTENT_INSIGHTS_BATCH_SIZE, 10)
        self.assertEqual(CONTENT_INSIGHTS_BATCH_SIZE, 5)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=50,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=50,
    )
    def test_configured_limits_are_clamped_and_support_bounded_parallelism(self):
        from .request_concurrency import configured_limits

        self.assertEqual(configured_limits(), (4, 2))
        with override_settings(
            INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=2,
            INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
        ):
            self.assertEqual(configured_limits(), (2, 2))
        with override_settings(
            INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
            INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=1,
        ):
            self.assertEqual(configured_limits(), (1, 1))

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=4,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_redis_permit_helper_uses_shared_global_and_account_slots(self):
        from concurrent.futures import ThreadPoolExecutor
        from .request_concurrency import _ACQUIRE_SCRIPT, insights_request_permit

        redis_fake = self.RedisFake()
        backend = SimpleNamespace(_cache=SimpleNamespace(get_client=Mock(return_value=redis_fake)))
        cache_collection = {"default": backend}

        def hold(account_id):
            with insights_request_permit(account_id) as stats:
                time.sleep(0.01)
                return stats

        with (
            patch("apps.insights.request_concurrency.caches", cache_collection),
            ThreadPoolExecutor(max_workers=4) as workers,
        ):
            results = list(workers.map(hold, ["account-a", "account-a", "account-b", "account-b"]))

        self.assertEqual(len(results), 4)
        self.assertTrue(all(result["permit_wait_seconds"] >= 0 for result in results))
        self.assertLessEqual(redis_fake.global_max, 4)
        self.assertLessEqual(max(redis_fake.account_max.values()), 2)
        self.assertIn("redis.call('TIME')", _ACQUIRE_SCRIPT)
        self.assertIn("ZCARD", _ACQUIRE_SCRIPT)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=1,
    )
    def test_redis_permit_helper_reports_time_spent_waiting(self):
        from concurrent.futures import ThreadPoolExecutor
        from .request_concurrency import insights_request_permit

        redis_fake = self.RedisFake()
        backend = SimpleNamespace(_cache=SimpleNamespace(get_client=Mock(return_value=redis_fake)))
        owner = insights_request_permit("account-a")
        with (
            patch("apps.insights.request_concurrency.caches", {"default": backend}),
            ThreadPoolExecutor(max_workers=1) as workers,
        ):
            owner.__enter__()
            waiting = workers.submit(self._acquire_and_measure_permit_wait)
            time.sleep(0.08)
            owner.__exit__(None, None, None)
            permit_wait_seconds = waiting.result(timeout=2)

        self.assertGreaterEqual(permit_wait_seconds, 0.05)

    @staticmethod
    def _acquire_and_measure_permit_wait():
        from .request_concurrency import insights_request_permit

        with insights_request_permit("account-a") as stats:
            return stats["permit_wait_seconds"]

    def test_permit_is_renewed_during_long_running_request(self):
        from .request_concurrency import InsightsPermitLeaseGroup, insights_request_permit

        redis_fake = self.RedisFake()
        backend = SimpleNamespace(_cache=SimpleNamespace(get_client=Mock(return_value=redis_fake)))
        group = InsightsPermitLeaseGroup(renew_interval_seconds=0.01)
        with (
            patch("apps.insights.request_concurrency.caches", {"default": backend}),
            patch("apps.insights.request_concurrency._permit_lease_ms", return_value=50),
            insights_request_permit("account-a", lease_group=group),
        ):
            time.sleep(0.08)

        self.assertGreaterEqual(redis_fake.renew_count, 1)
        self.assertEqual(redis_fake.slots["insights:{meta-insights}:inflight:v1"], {})

    def test_expired_worker_permit_is_reclaimed_and_stale_owner_cannot_release_new_owner(self):
        from .request_concurrency import InsightsPermitLeaseGroup, insights_request_permit

        redis_fake = self.RedisFake()
        backend = SimpleNamespace(_cache=SimpleNamespace(get_client=Mock(return_value=redis_fake)))
        stale_group = InsightsPermitLeaseGroup(renew_interval_seconds=1)
        with (
            patch("apps.insights.request_concurrency.caches", {"default": backend}),
            patch("apps.insights.request_concurrency._permit_lease_ms", return_value=20),
        ):
            abandoned = insights_request_permit("account-a", lease_group=stale_group)
            abandoned.__enter__()
            time.sleep(0.04)  # model a worker crash: its context never releases
            replacement_group = InsightsPermitLeaseGroup(renew_interval_seconds=1)
            with insights_request_permit("account-a", lease_group=replacement_group):
                global_key = "insights:{meta-insights}:inflight:v1"
                live_tokens = set(redis_fake.slots[global_key])
                abandoned.__exit__(None, None, None)
                self.assertEqual(set(redis_fake.slots[global_key]), live_tokens)
            replacement_group.cancel_event.set()
            stale_group.cancel_event.set()

    def test_stale_owner_renewal_and_redis_failure_are_fail_closed(self):
        from .request_concurrency import (
            InsightsRequestCoordinatorError,
            InsightsPermitLeaseGroup,
            _RENEW_SCRIPT,
            insights_request_permit,
        )

        redis_fake = self.RedisFake()
        backend = SimpleNamespace(_cache=SimpleNamespace(get_client=Mock(return_value=redis_fake)))
        with (
            patch("apps.insights.request_concurrency.caches", {"default": backend}),
            patch("apps.insights.request_concurrency._permit_lease_ms", return_value=20),
        ):
            abandoned = insights_request_permit(
                "account-a", lease_group=InsightsPermitLeaseGroup(renew_interval_seconds=1),
            )
            abandoned.__enter__()
            global_key = "insights:{meta-insights}:inflight:v1"
            account_key = next(key for key in redis_fake.slots if ":account:" in key)
            stale_token = next(iter(redis_fake.slots[global_key]))
            time.sleep(0.04)
            self.assertEqual(redis_fake.eval(
                _RENEW_SCRIPT, 2,
                global_key, account_key, stale_token, 20,
            ), 0)
            abandoned.__exit__(None, None, None)

        with (
            patch("apps.insights.request_concurrency.caches", {"default": backend}),
            patch("apps.insights.request_concurrency._redis_client", side_effect=OSError("redis down")),
            self.assertRaises(InsightsRequestCoordinatorError),
        ):
            with insights_request_permit("account-a"):
                self.fail("Provider work must not proceed without a Redis permit")


class InsightsSyncLifecycleObservabilityTests(_InsightsSyncWorkflowTestFixtures, TestCase):
    @staticmethod
    def lifecycle_events(captured):
        prefix = "INSIGHTS_SYNC_LIFECYCLE "
        return [
            json.loads(record.getMessage().split(prefix, 1)[1])
            for record in captured.records
            if prefix in record.getMessage()
        ]

    def make_expired_dispatch(self, *, previous_task_id="previous-task"):
        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.dispatch_attempt = 1
        self.content_work.celery_task_id = previous_task_id
        self.content_work.dispatch_expires_at = timezone.now() - timedelta(seconds=1)
        self.content_work.save(
            update_fields=(
                "status", "dispatch_attempt", "celery_task_id", "dispatch_expires_at", "updated_at",
            )
        )

    def test_initial_successful_dispatch_logs_reservation_and_publish_attempt(self):
        from .sync_service import dispatch_stage_work
        from .tasks import sync_instagram_content_batch_task

        def publish(*, kwargs, task_id):
            self.assertEqual(kwargs["dispatch_attempt"], 1)
            return SimpleNamespace(id=task_id)

        with (
            patch.object(sync_instagram_content_batch_task, "apply_async", side_effect=publish) as apply_async,
            self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured,
        ):
            self.assertTrue(dispatch_stage_work(self.content_work.id))

        events = self.lifecycle_events(captured)
        reserved = next(event for event in events if event["event"] == "INSIGHTS_WORK_RESERVED_FOR_PUBLISH")
        published = [event for event in events if event["event"] == "INSIGHTS_WORK_PUBLISH_ATTEMPT_COMPLETED"]
        self.assertEqual(reserved["sync_state_id"], str(self.state.id))
        self.assertEqual(reserved["work_id"], str(self.content_work.id))
        self.assertEqual(reserved["stage"], "content")
        self.assertEqual(reserved["generation"], 1)
        self.assertEqual(reserved["dispatch_attempt"], 1)
        self.assertEqual(
            datetime.fromisoformat(reserved["dispatch_expiry_timestamp"])
            - datetime.fromisoformat(reserved["reservation_timestamp"]),
            timedelta(seconds=300),
        )
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["publish_outcome"], "success")
        self.assertEqual(published[0]["publish_duration_ms"] >= 0, True)
        self.assertEqual(apply_async.call_args.kwargs["task_id"], published[0]["task_id"])

    def test_broker_publication_failure_logs_only_exception_category(self):
        from .sync_service import dispatch_stage_work
        from .tasks import sync_instagram_content_batch_task

        with (
            patch.object(
                sync_instagram_content_batch_task,
                "apply_async",
                side_effect=ConnectionError("access_token=must-not-be-logged"),
            ),
            self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured,
        ):
            self.assertFalse(dispatch_stage_work(self.content_work.id))

        events = self.lifecycle_events(captured)
        failure = next(
            event for event in events
            if event["event"] == "INSIGHTS_WORK_PUBLISH_ATTEMPT_COMPLETED"
        )
        self.assertEqual(failure["publish_outcome"], "failure")
        self.assertEqual(failure["exception_category"], "ConnectionError")
        self.assertNotIn("must-not-be-logged", "\n".join(captured.output))
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.PENDING)
        self.assertEqual(self.content_work.last_error_code, "broker_publish_failed")

    def test_expired_dispatch_recovery_logs_previous_attempt_context(self):
        from .sync_service import reconcile_insights_sync_work
        from .tasks import sync_instagram_content_batch_task

        self.make_expired_dispatch()

        def publish(*, kwargs, task_id):
            return SimpleNamespace(id=task_id)

        with (
            patch.object(sync_instagram_content_batch_task, "apply_async", side_effect=publish),
            self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured,
        ):
            result = reconcile_insights_sync_work()

        self.assertEqual(result["published"], 1)
        events = self.lifecycle_events(captured)
        recovery = next(
            event for event in events
            if event["event"] == "INSIGHTS_WORK_RECONCILIATION_SELECTED"
        )
        self.assertEqual(recovery["recovery_reason"], "dispatch_expired")
        self.assertEqual(recovery["previous_status"], InsightsSyncWorkStatus.DISPATCHED)
        self.assertEqual(recovery["previous_task_id"], "previous-task")
        self.assertIsNotNone(recovery["previous_dispatch_timestamp"])
        self.assertEqual(recovery["recovery_attempt_number"], 2)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.dispatch_attempt, 2)
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.DISPATCHED)

    def test_received_task_that_cannot_claim_is_logged(self):
        from .tasks import (
            _claim_stage_work_with_logging,
            _log_insights_task_received,
            sync_instagram_content_batch_task,
        )

        task_id = "unclaimable-task"
        request = SimpleNamespace(
            name=sync_instagram_content_batch_task.name,
            id=task_id,
            kwargs={
                "sync_state_id": str(self.state.id),
                "work_id": str(self.content_work.id),
                "stage": "content",
                "generation": 1,
                "dispatch_attempt": 1,
                "dispatched_at": timezone.now().isoformat(),
            },
        )
        with self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured:
            _log_insights_task_received(sender=sync_instagram_content_batch_task, request=request)
            claim = _claim_stage_work_with_logging(
                work_id=str(self.content_work.id),
                generation=1,
                sync_state_id=str(self.state.id),
                stage="content",
                task_id=task_id,
                dispatch_attempt=1,
            )

        self.assertIsNone(claim)
        events = self.lifecycle_events(captured)
        self.assertTrue(any(event["event"] == "INSIGHTS_WORK_TASK_RECEIVED" for event in events))
        failed = next(event for event in events if event["event"] == "INSIGHTS_WORK_CLAIM_FAILED")
        self.assertEqual(failed["claim_outcome"], "not_claimed")
        self.assertIn("claim_duration_ms", failed)

    def test_recovery_retry_claim_and_task_completion_are_logged(self):
        from .sync_service import reconcile_insights_sync_work
        from .tasks import (
            _claim_stage_work_with_logging,
            _log_insights_task_completed,
            sync_instagram_content_batch_task,
        )

        self.make_expired_dispatch()

        def publish(*, kwargs, task_id):
            return SimpleNamespace(id=task_id)

        with (
            patch.object(sync_instagram_content_batch_task, "apply_async", side_effect=publish),
            self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured,
        ):
            reconcile_insights_sync_work()
            self.content_work.refresh_from_db()
            task_id = self.content_work.celery_task_id
            claim = _claim_stage_work_with_logging(
                work_id=str(self.content_work.id),
                generation=self.content_work.generation,
                sync_state_id=str(self.state.id),
                stage="content",
                task_id=task_id,
                dispatch_attempt=self.content_work.dispatch_attempt,
            )
            _log_insights_task_completed(
                sender=sync_instagram_content_batch_task,
                task_id=task_id,
                state="SUCCESS",
                kwargs={
                    "sync_state_id": str(self.state.id),
                    "work_id": str(self.content_work.id),
                    "stage": "content",
                    "generation": 1,
                    "dispatch_attempt": 2,
                },
            )

        self.assertIsNotNone(claim)
        events = self.lifecycle_events(captured)
        self.assertTrue(any(event["event"] == "INSIGHTS_WORK_RECONCILIATION_SELECTED" for event in events))
        succeeded = next(event for event in events if event["event"] == "INSIGHTS_WORK_CLAIM_SUCCEEDED")
        self.assertEqual(succeeded["claim_outcome"], "claimed")
        completed = next(event for event in events if event["event"] == "INSIGHTS_WORK_TASK_COMPLETED")
        self.assertEqual(completed["task_state"], "SUCCESS")
        self.assertEqual(completed["task_id"], task_id)

    def test_duplicate_delivery_after_recovery_cannot_claim_work_twice(self):
        from .tasks import _claim_stage_work_with_logging

        self.content_work.status = InsightsSyncWorkStatus.DISPATCHED
        self.content_work.dispatch_attempt = 2
        self.content_work.save(update_fields=("status", "dispatch_attempt", "updated_at"))

        with self.assertLogs("apps.insights.sync_lifecycle", level="INFO") as captured:
            first = _claim_stage_work_with_logging(
                work_id=str(self.content_work.id), generation=1,
                sync_state_id=str(self.state.id), stage="content",
                task_id="recovery-delivery", dispatch_attempt=2,
            )
            self.content_work.refresh_from_db()
            first_claim_token = self.content_work.claim_token
            duplicate = _claim_stage_work_with_logging(
                work_id=str(self.content_work.id), generation=1,
                sync_state_id=str(self.state.id), stage="content",
                task_id="duplicate-delivery", dispatch_attempt=2,
            )

        self.assertIsNotNone(first)
        self.assertIsNone(duplicate)
        self.content_work.refresh_from_db()
        self.assertEqual(self.content_work.status, InsightsSyncWorkStatus.CLAIMED)
        self.assertEqual(self.content_work.claim_token, first_claim_token)
        outcomes = [event.get("claim_outcome") for event in self.lifecycle_events(captured)
                    if event["event"].startswith("INSIGHTS_WORK_CLAIM_") and "claim_outcome" in event]
        self.assertEqual(outcomes, ["claimed", "not_claimed"])
