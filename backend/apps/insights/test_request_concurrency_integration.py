"""Opt-in real Redis and PostgreSQL checks for Insights request coordination.

Run only with ``INSIGHTS_RUN_INFRA_INTEGRATION_TESTS=1`` and
``DJANGO_SETTINGS_MODULE=config.settings.integration``. Provider calls are
represented by local callbacks; this module never calls Meta.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import caches
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings


_RUN_INFRA = os.environ.get("INSIGHTS_RUN_INFRA_INTEGRATION_TESTS") == "1"


def _redis_test_keys():
    tag = f"meta-insights-it-{uuid.uuid4().hex}"
    prefix = f"insights:{{{tag}}}"
    global_key = f"{prefix}:inflight:v1"

    def account_key(account_id):
        digest = hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()
        return f"{prefix}:account:{digest}"

    return tag, global_key, account_key


_MULTIPROCESS_WORKER = r"""
import django, json, os, sys, time
from pathlib import Path
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.integration')
django.setup()
from django.test import override_settings
import apps.insights.request_concurrency as rc
args = json.loads(sys.argv[1])
prefix = args['prefix']
rc._GLOBAL_KEY = prefix + ':inflight:v1'
rc._account_key = lambda account_id: prefix + ':account:' + str(account_id)
client = rc._redis_client()
client.ping()
Path(args['ready']).touch()
deadline = time.monotonic() + 30
while not Path(args['start']).exists():
    if time.monotonic() > deadline:
        raise SystemExit(11)
    time.sleep(0.01)
with override_settings(
    INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=4,
    INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
):
    with rc.insights_request_permit(args['account']) as stats:
        Path(args['result']).write_text(json.dumps(stats), encoding='utf-8')
        time.sleep(0.45)
"""


@skipUnless(_RUN_INFRA, "Set INSIGHTS_RUN_INFRA_INTEGRATION_TESTS=1 to use real infrastructure.")
class RealRedisInsightsPermitIntegrationTests(SimpleTestCase):
    def setUp(self):
        self.tag, self.global_key, self.account_key = _redis_test_keys()
        self.redis = caches["default"]._cache.get_client(write=True)
        self.assertTrue(self.redis.ping())

    def _isolate_redis_keys(self):
        from . import request_concurrency

        return (
            patch.object(request_concurrency, "_GLOBAL_KEY", self.global_key),
            patch.object(request_concurrency, "_account_key", self.account_key),
        )

    def test_separate_processes_obey_global_and_account_limits_and_release(self):
        accounts = ["account-a", "account-a", "account-a", "account-b", "account-b", "account-b"]
        with tempfile.TemporaryDirectory(prefix="insights-redis-it-") as temp_dir:
            root = Path(temp_dir)
            start_file = root / "start"
            processes = []
            try:
                for index, account in enumerate(accounts):
                    args = {
                        "prefix": f"insights:{{{self.tag}}}",
                        "account": account,
                        "ready": str(root / f"ready-{index}"),
                        "start": str(start_file),
                        "result": str(root / f"result-{index}.json"),
                    }
                    processes.append(subprocess.Popen(
                        [sys.executable, "-c", _MULTIPROCESS_WORKER, json.dumps(args)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd=os.getcwd(),
                    ))

                ready_deadline = time.monotonic() + 30
                while not all((root / f"ready-{index}").exists() for index in range(len(accounts))):
                    self.assertLess(time.monotonic(), ready_deadline, "worker processes did not become ready")
                    self.assertTrue(all(process.poll() is None for process in processes), "worker process exited before start")
                    time.sleep(0.02)
                start_file.touch()
                for process in processes:
                    self.assertEqual(process.wait(timeout=20), 0)

                stats = [
                    json.loads((root / f"result-{index}.json").read_text(encoding="utf-8"))
                    for index in range(len(accounts))
                ]
                self.assertEqual(max(item["global_in_flight"] for item in stats), 4)
                self.assertEqual(max(
                    item["account_in_flight"]
                    for item, account in zip(stats, accounts)
                    if account == "account-a"
                ), 2)
                self.assertEqual(max(
                    item["account_in_flight"]
                    for item, account in zip(stats, accounts)
                    if account == "account-b"
                ), 2)
                self.assertEqual(self.redis.zcard(self.global_key), 0)
                self.assertEqual(self.redis.zcard(self.account_key("account-a")), 0)
                self.assertEqual(self.redis.zcard(self.account_key("account-b")), 0)
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_real_redis_permit_renews_and_releases_for_a_long_request(self):
        from .request_concurrency import InsightsPermitLeaseGroup, insights_request_permit

        global_patch, account_patch = self._isolate_redis_keys()
        group = InsightsPermitLeaseGroup(renew_interval_seconds=0.025)
        with (
            global_patch,
            account_patch,
            patch("apps.insights.request_concurrency._permit_lease_ms", return_value=300),
            insights_request_permit("account-a", lease_group=group),
        ):
            time.sleep(0.55)
            entries = self.redis.zrange(self.global_key, 0, -1, withscores=True)
            self.assertEqual(len(entries), 1)
            server_time = self.redis.time()
            server_now_ms = server_time[0] * 1000 + server_time[1] // 1000
            self.assertGreater(entries[0][1], server_now_ms)
        self.assertEqual(self.redis.zcard(self.global_key), 0)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=1,
    )
    def test_expired_permit_is_reclaimed_and_stale_release_cannot_remove_new_owner(self):
        from .request_concurrency import (
            InsightsPermitLeaseGroup,
            _ACQUIRE_SCRIPT,
            _RELEASE_SCRIPT,
            insights_request_permit,
        )

        global_patch, account_patch = self._isolate_redis_keys()
        old_token = uuid.uuid4().hex
        with global_patch, account_patch:
            acquired = self.redis.eval(
                _ACQUIRE_SCRIPT, 2, self.global_key, self.account_key("account-a"),
                150, 1, 1, old_token,
            )
            self.assertEqual(int(acquired[0]), 1)
            time.sleep(0.22)
            with patch("apps.insights.request_concurrency._permit_lease_ms", return_value=300):
                with insights_request_permit(
                    "account-a", lease_group=InsightsPermitLeaseGroup(renew_interval_seconds=1),
                ):
                    entries = self.redis.zrange(self.global_key, 0, -1)
                    self.assertEqual(len(entries), 1)
                    self.assertNotIn(old_token.encode("ascii"), entries)
                    self.redis.eval(
                        _RELEASE_SCRIPT, 2,
                        self.global_key, self.account_key("account-a"), old_token,
                    )
                    self.assertEqual(self.redis.zcard(self.global_key), 1)
            self.assertEqual(self.redis.zcard(self.global_key), 0)

    @override_settings(
        INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT=1,
        INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT=2,
    )
    def test_rate_limit_cancels_real_redis_waiter_before_provider_callback(self):
        from .request_concurrency import insights_request_permit as real_permit
        from .sync_service import _run_bounded_insights_requests
        from apps.integrations.meta.exceptions import MetaAPIError

        global_patch, account_patch = self._isolate_redis_keys()
        waiter_attempted = threading.Event()
        attempts_lock = threading.Lock()
        attempts = 0
        provider_calls = []

        def observed_permit(account_id, **kwargs):
            nonlocal attempts
            with attempts_lock:
                attempts += 1
                if attempts == 2:
                    waiter_attempted.set()
            return real_permit(account_id, **kwargs)

        def fetch_one(position, media_id, before_send):
            provider_calls.append(media_id)
            self.assertTrue(waiter_attempted.wait(timeout=5))
            raise MetaAPIError("mock rate limit", status_code=429)

        claim = {
            "sync_state_id": "redis-integration-sync",
            "work_id": "redis-integration-work",
            "generation": 1,
            "claim_token": "redis-integration-claim",
            "provider_retry_count": 0,
        }
        with (
            global_patch,
            account_patch,
            patch("apps.insights.sync_service.insights_request_permit", observed_permit),
            patch("apps.insights.sync_service.heartbeat_stage_work"),
        ):
            results, _ = _run_bounded_insights_requests(
                jobs=[(0, "rate-limited"), (1, "must-not-send")],
                account=type("Account", (), {"id": "account-a"})(),
                claim=claim,
                provider="facebook",
                fetch_one=fetch_one,
            )

        self.assertEqual(len(provider_calls), 1)
        called_media_id = provider_calls[0]
        self.assertIn(called_media_id, {"rate-limited", "must-not-send"})
        called_result = next(item for item in results if item["media_id"] == called_media_id)
        waiting_result = next(item for item in results if item["media_id"] != called_media_id)
        self.assertEqual(called_result.get("reason"), "rate_limited")
        self.assertTrue(waiting_result.get("cancelled_before_send"))
        self.assertEqual(sum(bool(item.get("cancelled_before_send")) for item in results), 1)
        self.assertEqual(sum(item.get("reason") == "rate_limited" for item in results), 1)
        self.assertEqual(self.redis.zcard(self.global_key), 0)


@skipUnless(_RUN_INFRA, "Set INSIGHTS_RUN_INFRA_INTEGRATION_TESTS=1 to use the authorized PostgreSQL test database.")
class InsightsIntegrationDatabaseIdentityTests(TestCase):
    def test_database_backed_tests_are_connected_to_test_postgres(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            self.assertEqual(cursor.fetchone()[0], "test_postgres")

