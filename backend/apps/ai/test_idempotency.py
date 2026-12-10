import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from django.test import TransactionTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import User
from .exceptions import AICaptionGenerationError
from .idempotency import IDEMPOTENCY_SCOPE, IDEMPOTENCY_TTL_SECONDS
from .models import AICaptionIdempotencyRecord
from .views import AICaptionChatAPIView


SUCCESS_RESULT = {
    "caption": "A verified caption.",
    "hashtags": ["#Example"],
    "extracted_info": {"category": "other", "sections": []},
    "warnings": [],
    "hashtag_count": 1,
}


class NoThrottleCaptionChatAPIView(AICaptionChatAPIView):
    throttle_classes = []


class AICaptionRequestIdempotencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.factory = APIRequestFactory()
        self.view = NoThrottleCaptionChatAPIView.as_view()
        self.user = User.objects.create_user(
            email="caption-idempotency@example.test",
            password="test-only-password",
            first_name="Test",
        )

    def post(self, *, key, message="Write a caption.", user=None):
        request = self.factory.post(
            "/api/ai/captions/chat/",
            {"message": message, "hashtag_count": "1"},
            format="multipart",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        force_authenticate(request, user=user or self.user)
        return self.view(request)

    def test_same_key_replays_successful_response_without_second_generation(self):
        key = str(uuid4())
        with patch(
            "apps.ai.views.GeminiCaptionService.generate",
            return_value=SUCCESS_RESULT,
        ) as generate:
            first = self.post(key=key)
            replay = self.post(key=key)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data, first.data)
        generate.assert_called_once()

    def test_concurrent_duplicate_returns_in_progress_and_generates_once(self):
        key = str(uuid4())
        started = threading.Event()
        finish = threading.Event()
        call_count = 0
        count_lock = threading.Lock()

        def generate(**_kwargs):
            nonlocal call_count
            with count_lock:
                call_count += 1
            started.set()
            if not finish.wait(timeout=10):
                raise TimeoutError("test provider release timed out")
            return SUCCESS_RESULT

        with patch("apps.ai.views.GeminiCaptionService.generate", side_effect=generate):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first_future = executor.submit(self.post, key=key)
                self.assertTrue(started.wait(timeout=5))
                duplicate = self.post(key=key)
                finish.set()
                first = first_future.result(timeout=10)

            replay = self.post(key=key)

        self.assertEqual(duplicate.status_code, 409)
        self.assertIn("still processing", duplicate.data["message"])
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(call_count, 1)

    def test_same_key_with_different_payload_is_rejected(self):
        key = str(uuid4())
        with patch(
            "apps.ai.views.GeminiCaptionService.generate",
            return_value=SUCCESS_RESULT,
        ) as generate:
            first = self.post(key=key, message="Write a caption.")
            mismatch = self.post(key=key, message="Write a different caption.")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(mismatch.status_code, 409)
        self.assertIn("different caption request", mismatch.data["message"])
        generate.assert_called_once()

    def test_same_key_is_isolated_between_authenticated_users(self):
        key = str(uuid4())
        other_user = User.objects.create_user(
            email="other-caption-user@example.test",
            password="test-only-password",
            first_name="Other",
        )
        with patch(
            "apps.ai.views.GeminiCaptionService.generate",
            return_value=SUCCESS_RESULT,
        ) as generate:
            first = self.post(key=key)
            second = self.post(key=key, user=other_user)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(
            AICaptionIdempotencyRecord.objects.filter(
                scope=IDEMPOTENCY_SCOPE,
            ).count(),
            2,
        )

    def test_failed_operation_can_be_retried_with_the_same_key(self):
        key = str(uuid4())
        with patch(
            "apps.ai.views.GeminiCaptionService.generate",
            side_effect=[AICaptionGenerationError("safe failure"), SUCCESS_RESULT],
        ) as generate:
            failed = self.post(key=key)
            retried = self.post(key=key)

        self.assertEqual(failed.status_code, 502)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(
            AICaptionIdempotencyRecord.objects.get(
                user=self.user,
                scope=IDEMPOTENCY_SCOPE,
            ).state,
            AICaptionIdempotencyRecord.State.COMPLETED,
        )

    def test_expired_record_is_removed_and_key_can_be_claimed_again(self):
        key = str(uuid4())
        from apps.ai.idempotency import normalize_idempotency_key

        expired = AICaptionIdempotencyRecord.objects.create(
            user=self.user,
            scope=IDEMPOTENCY_SCOPE,
            key_digest=hashlib.sha256(
                normalize_idempotency_key(key).encode("ascii")
            ).hexdigest(),
            payload_digest="old-payload-digest",
            state=AICaptionIdempotencyRecord.State.COMPLETED,
            response_data={"old": True},
            expires_at=timezone.now() - timedelta(seconds=1),
        )

        with patch(
            "apps.ai.views.GeminiCaptionService.generate",
            return_value=SUCCESS_RESULT,
        ) as generate:
            response = self.post(key=key)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            AICaptionIdempotencyRecord.objects.filter(pk=expired.pk).exists()
        )
        self.assertEqual(generate.call_count, 1)
        new_record = AICaptionIdempotencyRecord.objects.get(
            user=self.user,
            scope=IDEMPOTENCY_SCOPE,
        )
        self.assertEqual(new_record.state, AICaptionIdempotencyRecord.State.COMPLETED)
        self.assertGreater(
            (new_record.expires_at - timezone.now()).total_seconds(),
            IDEMPOTENCY_TTL_SECONDS - 5,
        )

    def test_invalid_key_is_rejected_without_calling_provider(self):
        with patch("apps.ai.views.GeminiCaptionService.generate") as generate:
            response = self.post(key="not-a-uuid")

        self.assertEqual(response.status_code, 400)
        generate.assert_not_called()