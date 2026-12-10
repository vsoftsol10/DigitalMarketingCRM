import io
import json
import random
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from groq import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
)
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.common.throttles import RedisRateThrottle
from .gemini_client import _log_performance

from .exceptions import AICaptionGenerationError
from .exceptions import AICaptionPayloadTooLarge
from .serializers import AICaptionChatSerializer
from .views import AICaptionGenerateAPIView
from .views import AICaptionChatAPIView
from .vision_client import GroqVisionClient
from .vision_service import AICaptionVisionService


class InMemoryAtomicRedis:
    """Deterministic in-memory stand-in for the limiter's atomic EVAL."""

    def __init__(self):
        self.now_ms = 0
        self.counters = {}
        self.keys_seen = []

    def advance(self, milliseconds):
        self.now_ms += milliseconds

    def eval(self, _script, key_count, *keys_and_windows):
        keys = keys_and_windows[:key_count]
        windows_ms = keys_and_windows[key_count:]
        self.keys_seen.extend(keys)
        values = []
        for key, window_ms in zip(keys, windows_ms):
            counter = self.counters.get(key)
            if counter and counter[1] <= self.now_ms:
                counter = None
            if counter is None:
                counter = [0, self.now_ms + window_ms]
            counter[0] += 1
            self.counters[key] = counter
            values.extend((counter[0], counter[1] - self.now_ms))
        return values


@override_settings(
    DMC_RATE_LIMITS={"ai_caption_generate": ((5, 60), (50, 86400))},
    DMC_RATE_LIMIT_REDIS_FAILURE_POLICY="closed",
)
class AICaptionRateLimitTests(SimpleTestCase):
    databases = set()

    def setUp(self):
        self.factory = APIRequestFactory()
        self.redis = InMemoryAtomicRedis()
        self.redis_patcher = patch.object(
            RedisRateThrottle,
            "_redis_client",
            return_value=self.redis,
        )
        self.redis_patcher.start()
        self.addCleanup(self.redis_patcher.stop)
        self.service_patcher = patch(
            "apps.ai.views.AICaptionService.generate_captions",
            return_value=["First caption", "Second caption", "Third caption"],
        )
        self.generate_captions = self.service_patcher.start()
        self.addCleanup(self.service_patcher.stop)
        self.view = AICaptionGenerateAPIView.as_view()

    def post(self, user_id="synthetic-user", payload=None):
        request = self.factory.post(
            "/api/ai/captions/generate/",
            payload
            or {
                "prompt": "Synthetic prompt",
                "tone": "PROFESSIONAL",
                "length": "SHORT",
                "include_emoji": False,
                "include_hashtags": False,
                "include_cta": False,
            },
            format="json",
        )
        force_authenticate(
            request,
            user=SimpleNamespace(pk=user_id, is_authenticated=True),
        )
        return self.view(request)

    def test_under_limit_preserves_caption_response_and_service_arguments(self):
        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["success"])
        self.assertEqual(response.data["message"], "AI captions generated successfully.")
        self.assertEqual(
            response.data["data"],
            [
                {"id": 1, "title": "Professional", "caption": "First caption"},
                {"id": 2, "title": "Engaging", "caption": "Second caption"},
                {"id": 3, "title": "Promotional", "caption": "Third caption"},
            ],
        )
        self.generate_captions.assert_called_once_with(
            prompt="Synthetic prompt",
            tone="PROFESSIONAL",
            length="SHORT",
            include_emoji=False,
            include_hashtags=False,
            include_cta=False,
        )

    def test_minute_limit_is_five_per_authenticated_user(self):
        responses = [self.post() for _ in range(6)]

        self.assertTrue(all(response.status_code == 200 for response in responses[:5]))
        self.assertEqual(responses[5].status_code, 429)
        self.assertIn("Retry-After", responses[5])
        self.assertEqual(int(responses[5]["Retry-After"]), 60)

    def test_daily_limit_is_fifty_per_authenticated_user(self):
        responses = []
        for _ in range(10):
            responses.extend(self.post() for _ in range(5))
            self.redis.advance(60_000)

        limited = self.post()

        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(limited.status_code, 429)
        self.assertIn("Retry-After", limited)
        self.assertGreater(int(limited["Retry-After"]), 60)

    def test_different_users_have_separate_counters(self):
        limited_user_responses = [self.post("user-one") for _ in range(6)]
        other_user_response = self.post("user-two")

        self.assertEqual(limited_user_responses[-1].status_code, 429)
        self.assertEqual(other_user_response.status_code, 200)

    def test_redis_keys_use_hashed_authenticated_user_subject(self):
        self.post("private-user-identifier")

        self.assertEqual(len(self.redis.keys_seen), 2)
        for key in self.redis.keys_seen:
            self.assertTrue(key.startswith("dmc:ratelimit:v1:ai_caption_generate:"))
            self.assertNotIn("private-user-identifier", key)

    def test_request_validation_still_returns_existing_error_response(self):
        response = self.post(payload={"prompt": "Synthetic prompt"})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.generate_captions.assert_not_called()


def make_test_image(*, width=16, height=12, image_format="PNG", mime_type=None):
    output = io.BytesIO()
    Image.new("RGB", (width, height), color=(120, 40, 180)).save(
        output,
        format=image_format,
    )
    image_bytes = output.getvalue()
    detected_mime = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
    }[image_format]
    return SimpleUploadedFile(
        "poster." + image_format.lower(),
        image_bytes,
        content_type=mime_type or detected_mime,
    )


def make_padded_test_image(size):
    image = make_test_image()
    image_bytes = image.read()
    if len(image_bytes) > size:
        raise ValueError("Requested padded image size is smaller than the source image.")
    return SimpleUploadedFile(
        "poster.png",
        image_bytes + (b"\0" * (size - len(image_bytes))),
        content_type="image/png",
    )


def make_high_entropy_test_image(image_format, *, width=3_400, height=2_000):
    pixel_data = random.Random(2026).randbytes(width * height * 3)
    image = Image.frombytes("RGB", (width, height), pixel_data)
    output = io.BytesIO()
    options = {
        "JPEG": {"quality": 100, "optimize": False},
        "PNG": {},
        "WEBP": {"quality": 100, "method": 0},
    }[image_format]
    try:
        image.save(output, format=image_format, **options)
    finally:
        image.close()

    mime_type = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
    }[image_format]
    return SimpleUploadedFile(
        "high-entropy." + image_format.lower(),
        output.getvalue(),
        content_type=mime_type,
    )


def make_animated_image(image_format="WEBP"):
    output = io.BytesIO()
    frames = [
        Image.new("RGB", (16, 12), color="red"),
        Image.new("RGB", (16, 12), color="blue"),
    ]
    frames[0].save(
        output,
        format=image_format,
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
    )
    image_mime_type = "image/webp" if image_format == "WEBP" else "image/gif"
    return SimpleUploadedFile(
        "animated." + image_format.lower(),
        output.getvalue(),
        content_type=image_mime_type,
    )


def valid_chat_result(hashtag_count=5):
    return {
        "caption": "A careful caption based on the poster.",
        "hashtags": [f"#tag{index}" for index in range(1, hashtag_count + 1)],
        "extracted_info": {
            "category": "product_advertisement",
            "sections": [{
                "heading": "Product Details",
                "items": [{
                    "label": "Product",
                    "value": "Visible product",
                    "source": "poster",
                }],
            }],
            "brand": None,
            "product_or_service": "Visible product",
            "price": None,
            "features": [],
            "offers": [],
            "address": None,
            "contact": None,
        },
        "warnings": ["The poster does not show a readable price."],
        "hashtag_count": hashtag_count,
    }


@override_settings(
    DMC_RATE_LIMITS={"ai_caption_generate": ((5, 60), (50, 86400))},
    DMC_RATE_LIMIT_REDIS_FAILURE_POLICY="closed",
)
class AICaptionChatAPITests(SimpleTestCase):
    databases = set()

    def setUp(self):
        self.factory = APIRequestFactory()
        self.redis = InMemoryAtomicRedis()
        self.redis_patcher = patch.object(
            RedisRateThrottle,
            "_redis_client",
            return_value=self.redis,
        )
        self.redis_patcher.start()
        self.addCleanup(self.redis_patcher.stop)
        self.generate_patcher = patch(
            "apps.ai.views.GeminiCaptionService.generate",
            return_value=valid_chat_result(),
        )
        self.generate = self.generate_patcher.start()
        self.addCleanup(self.generate_patcher.stop)
        self.chat_view = AICaptionChatAPIView.as_view()

    def post(self, payload=None, *, authenticated=True):
        request = self.factory.post(
            "/api/ai/captions/chat/",
            payload if payload is not None else {"image": make_test_image()},
            format="multipart",
        )
        if authenticated:
            force_authenticate(
                request,
                user=SimpleNamespace(pk="chat-user", is_authenticated=True),
            )
        return self.chat_view(request)

    def test_authenticated_valid_image_returns_structured_chat_response(self):
        response = self.post({
            "image": make_test_image(),
            "message": "Please describe the product.",
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["success"])
        self.assertEqual(response.data["data"]["caption"], valid_chat_result()["caption"])
        self.assertEqual(len(response.data["data"]["hashtags"]), 5)
        self.assertEqual(
            set(response.data["data"]),
            {"caption", "hashtags", "extracted_info", "warnings", "hashtag_count"},
        )
        self.generate.assert_called_once()
        self.assertEqual(self.generate.call_args.kwargs["hashtag_count"], 5)

    def test_endpoint_processing_duration_is_recorded_with_safe_fields(self):
        with patch("apps.ai.views._log_performance") as log_performance:
            response = self.post({"image": make_test_image()})

        self.assertEqual(response.status_code, 200)
        extra = log_performance.call_args.kwargs
        self.assertEqual(extra["operation"], "endpoint_processing")
        self.assertEqual(extra["failure_category"], "success")
        self.assertEqual(extra["http_status"], 200)
        self.assertGreaterEqual(extra["elapsed_ms"], 0)

    def test_endpoint_processing_failure_duration_is_recorded(self):
        self.generate.side_effect = AICaptionGenerationError("safe provider failure")
        with patch("apps.ai.views._log_performance") as log_performance:
            response = self.post()

        self.assertEqual(response.status_code, 502)
        extra = log_performance.call_args.kwargs
        self.assertEqual(extra["operation"], "endpoint_processing")
        self.assertEqual(extra["failure_category"], "failure")
        self.assertEqual(extra["http_status"], 502)
        self.assertGreaterEqual(extra["elapsed_ms"], 0)

    def test_endpoint_and_gemini_stage_logs_share_correlation_id(self):
        def generate_with_stage_log(**kwargs):
            _log_performance(
                operation="generate_content",
                elapsed_ms=1,
                failure_category="success",
            )
            return valid_chat_result()

        self.generate.side_effect = generate_with_stage_log
        with self.assertLogs("apps.ai.gemini_performance", level="INFO") as captured:
            response = self.post({"image": make_test_image()})

        self.assertEqual(response.status_code, 200)
        records = captured.records
        self.assertEqual(
            {record.request_id for record in records},
            {records[0].request_id},
        )
        self.assertRegex(records[0].request_id, r"^[0-9a-f]{32}$")
        self.assertIn("generate_content", {record.operation for record in records})
        self.assertIn("endpoint_processing", {record.operation for record in records})

    def test_follow_up_passes_image_message_history_and_hashtag_count_to_gemini(self):
        history = [
            {"role": "user", "content": "Describe this poster."},
            {"role": "assistant", "content": "Previous caption."},
        ]
        response = self.post({
            "image": make_test_image(),
            "messages": json.dumps(history),
            "message": "Correct the product name.",
            "hashtag_count": "3",
        })

        self.assertEqual(response.status_code, 200)
        kwargs = self.generate.call_args.kwargs
        self.assertIsInstance(kwargs["image_bytes"], bytes)
        self.assertEqual(kwargs["image_mime_type"], "image/png")
        self.assertEqual(kwargs["message"], "Correct the product name.")
        self.assertEqual(kwargs["messages"], history)
        self.assertEqual(kwargs["hashtag_count"], 3)

    def test_repeated_images_are_normalized_and_passed_to_gemini_in_order(self):
        response = self.post({
            "images": [
                make_test_image(image_format="JPEG"),
                make_test_image(image_format="WEBP"),
                make_test_image(image_format="PNG"),
            ],
            "message": "Write one caption for this carousel.",
        })

        self.assertEqual(response.status_code, 200, response.data)
        kwargs = self.generate.call_args.kwargs
        self.assertIsNone(kwargs["image_bytes"])
        self.assertIsNone(kwargs["image_mime_type"])
        self.assertEqual(
            [image["image_mime_type"] for image in kwargs["images"]],
            ["image/jpeg", "image/webp", "image/png"],
        )
        self.assertTrue(
            all(isinstance(image["image_bytes"], bytes) for image in kwargs["images"])
        )

    def test_singular_and_repeated_image_fields_are_rejected_together(self):
        response = self.post({
            "image": make_test_image(),
            "images": [make_test_image()],
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("not both", str(response.data))
        self.generate.assert_not_called()

    def test_invalid_image_in_middle_of_carousel_rejects_entire_batch(self):
        response = self.post({
            "images": [
                make_test_image(),
                SimpleUploadedFile("broken.png", b"not an image", content_type="image/png"),
                make_test_image(image_format="WEBP"),
            ],
            "message": "Write one caption.",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("1", str(response.data))
        self.generate.assert_not_called()

    def test_animated_or_mime_mismatched_carousel_image_rejects_entire_batch(self):
        invalid_batches = (
            [make_test_image(), make_animated_image("WEBP")],
            [make_test_image(), make_test_image(mime_type="image/jpeg")],
            [make_test_image(), make_animated_image("GIF")],
        )
        for images in invalid_batches:
            with self.subTest(image_count=len(images)):
                response = self.post({"images": images, "message": "Write one caption."})
                self.assertEqual(response.status_code, 400)
                self.generate.assert_not_called()

    @override_settings(AI_CAPTION_MAX_RAW_IMAGE_BYTES=20)
    def test_individual_carousel_raw_limit_is_enforced(self):
        response = self.post({
            "images": [make_test_image(), make_test_image()],
            "message": "Write one caption.",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("upload limit", str(response.data).lower())
        self.generate.assert_not_called()

    def test_individual_carousel_normalized_limit_is_enforced(self):
        image = make_test_image()
        source_bytes = image.read()
        original_save = Image.Image.save

        def save_with_larger_normalized_output(image_object, fp, *args, **kwargs):
            original_save(image_object, fp, *args, **kwargs)
            fp.write(b"x" * 256)

        with (
            override_settings(
                AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
                AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=len(source_bytes),
            ),
            patch(
                "apps.ai.serializers.Image.Image.save",
                new=save_with_larger_normalized_output,
            ),
        ):
            response = self.post({
                "images": [SimpleUploadedFile(
                    "poster.png", source_bytes, content_type="image/png"
                )],
                "message": "Write one caption.",
            })

        self.assertEqual(response.status_code, 400)
        self.assertIn("processed AI reference image", str(response.data))
        self.generate.assert_not_called()

    def test_normalized_image_limit_accepts_below_14_mib_and_rejects_above(self):
        limit = 14 * 1024 * 1024
        source = make_test_image()
        source_bytes = source.read()
        original_save = Image.Image.save

        for output_size, expected_valid in ((limit - 1, True), (limit + 1, False)):
            with self.subTest(output_size=output_size):
                def save_with_target_size(image_object, fp, *args, **kwargs):
                    original_save(image_object, fp, *args, **kwargs)
                    padding_size = output_size - fp.tell()
                    if padding_size > 0:
                        fp.write(b"x" * padding_size)

                with (
                    override_settings(
                        AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
                        AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=limit,
                    ),
                    patch(
                        "apps.ai.serializers.Image.Image.save",
                        new=save_with_target_size,
                    ),
                ):
                    serializer = AICaptionChatSerializer(
                        data={
                            "image": SimpleUploadedFile(
                                "poster.png", source_bytes, content_type="image/png"
                            )
                        }
                    )
                    self.assertEqual(serializer.is_valid(), expected_valid)
                    if expected_valid:
                        self.assertEqual(
                            len(serializer.validated_data["image_bytes"]), output_size
                        )
                    else:
                        self.assertIn(
                            "14 MiB", str(serializer.errors)
                        )

    @patch("apps.ai.serializers._MAX_CAROUSEL_RAW_BYTES", 100)
    def test_carousel_aggregate_raw_limit_is_checked_before_image_decoding(self):
        response = self.post({
            "images": [
                SimpleUploadedFile("first.png", b"x" * 60, content_type="image/png"),
                SimpleUploadedFile("second.png", b"y" * 60, content_type="image/png"),
            ],
            "message": "Write one caption.",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("combined carousel images", str(response.data))
        self.generate.assert_not_called()

    @patch("apps.ai.serializers._MAX_CAROUSEL_NORMALIZED_BYTES", 1)
    def test_carousel_aggregate_normalized_limit_rejects_entire_batch(self):
        response = self.post({
            "images": [make_test_image(), make_test_image(image_format="WEBP")],
            "message": "Write one caption.",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("combined processed carousel images", str(response.data))
        self.generate.assert_not_called()

    def test_carousel_normalized_limit_accepts_below_144_mib_and_rejects_above(self):
        class SizedImageBytes:
            def __init__(self, size):
                self.size = size

            def __len__(self):
                return self.size

        aggregate_limit = 144 * 1024 * 1024
        for output_total, expected_valid in (
            (aggregate_limit - 1, True),
            (aggregate_limit + 1, False),
        ):
            with self.subTest(output_total=output_total):
                image_sizes = [output_total // 10] * 10
                image_sizes[-1] += output_total - sum(image_sizes)
                normalized_outputs = iter(image_sizes)

                def normalized_image(_serializer, _uploaded_file):
                    return {
                        "image_bytes": SizedImageBytes(next(normalized_outputs)),
                        "image_mime_type": "image/jpeg",
                    }

                with (
                    override_settings(
                        AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=20 * 1024 * 1024,
                    ),
                    patch(
                        "apps.ai.serializers._MAX_CAROUSEL_NORMALIZED_BYTES",
                        aggregate_limit,
                    ),
                    patch.object(
                        AICaptionChatSerializer,
                        "_normalize_image_file",
                        new=normalized_image,
                    ),
                ):
                    serializer = AICaptionChatSerializer(
                        data={
                            "images": [make_test_image() for _ in range(10)],
                            "message": "Write one caption.",
                        }
                    )
                    self.assertEqual(serializer.is_valid(), expected_valid)
                    if expected_valid:
                        self.assertEqual(
                            sum(
                                len(image["image_bytes"])
                                for image in serializer.validated_data["images"]
                            ),
                            output_total,
                        )
                    else:
                        self.assertIn(
                            "combined processed carousel images",
                            str(serializer.errors),
                        )

    def test_carousel_accepts_one_five_and_ten_images(self):
        for image_count in (1, 5, 10):
            with self.subTest(image_count=image_count):
                response = self.post({
                    "images": [make_test_image() for _ in range(image_count)],
                    "message": "Write one caption.",
                })

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(len(self.generate.call_args.kwargs["images"]), image_count)
                self.generate.reset_mock()

    def test_carousel_rejects_more_than_ten_images(self):
        response = self.post({
            "images": [make_test_image() for _ in range(11)],
            "message": "Write one caption.",
        })

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_raw_image_limit_accepts_exactly_30_mib_and_rejects_one_byte_over(self):
        exact_limit = make_test_image()
        exact_limit.size = 30 * 1024 * 1024
        serializer = AICaptionChatSerializer(data={"image": exact_limit})
        self.assertTrue(serializer.is_valid(), serializer.errors)

        oversized = make_test_image()
        oversized.size = 30 * 1024 * 1024 + 1
        serializer = AICaptionChatSerializer(data={"image": oversized})
        self.assertFalse(serializer.is_valid())
        self.assertIn("upload limit", str(serializer.errors).lower())

    def test_carousel_accepts_exactly_300_mib_combined_raw_upload(self):
        images = [make_test_image() for _ in range(10)]
        for image in images:
            image.size = 30 * 1024 * 1024

        serializer = AICaptionChatSerializer(data={
            "images": images,
            "message": "Write one caption.",
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(serializer.validated_data["images"]), 10)

    @override_settings(AI_CAPTION_MAX_RAW_IMAGE_BYTES=40 * 1024 * 1024)
    def test_carousel_rejects_combined_raw_upload_over_300_mib(self):
        images = [make_test_image() for _ in range(10)]
        for image in images:
            image.size = 31 * 1024 * 1024

        serializer = AICaptionChatSerializer(data={
            "images": images,
            "message": "Write one caption.",
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn("combined carousel images", str(serializer.errors).lower())

    def test_follow_up_passes_validated_previous_structured_result_to_gemini(self):
        previous_result = valid_chat_result(hashtag_count=3)
        history = [
            {"role": "user", "content": "Write a caption."},
            {"role": "assistant", "content": "Caption: Previous caption."},
        ]
        response = self.post({
            "image": make_test_image(),
            "messages": json.dumps(history),
            "message": "Change the address.",
            "previous_result": json.dumps(previous_result),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.generate.call_args.kwargs["previous_result"]["caption"],
            previous_result["caption"],
        )
        self.assertEqual(
            self.generate.call_args.kwargs["previous_result"]["extracted_info"]["dates"],
            [],
        )
        self.assertEqual(self.generate.call_args.kwargs["hashtag_count"], 3)

    def test_previous_result_accepts_legacy_extracted_information_shape(self):
        previous_result = valid_chat_result()
        previous_result["extracted_info"].pop("category")
        previous_result["extracted_info"].pop("sections")
        history = json.dumps([
            {"role": "user", "content": "Write a caption."},
            {"role": "assistant", "content": "Previous caption."},
        ])

        response = self.post({
            "image": make_test_image(),
            "messages": history,
            "message": "Change the address.",
            "previous_result": json.dumps(previous_result),
        })

        self.assertEqual(response.status_code, 200)
        previous = self.generate.call_args.kwargs["previous_result"]
        self.assertEqual(previous["extracted_info"]["category"], "other")
        self.assertEqual(previous["extracted_info"]["sections"], [])

    def test_previous_result_rejects_duplicate_dynamic_information(self):
        previous_result = valid_chat_result()
        duplicate = {"label": "Vacancies", "value": "30", "source": "poster"}
        previous_result["extracted_info"]["sections"] = [
            {"heading": "Job Details", "items": [duplicate]},
            {"heading": "Requirements", "items": [duplicate]},
        ]
        history = json.dumps([
            {"role": "user", "content": "Write a caption."},
            {"role": "assistant", "content": "Previous caption."},
        ])

        response = self.post({
            "image": make_test_image(),
            "messages": history,
            "message": "Change the number of vacancies.",
            "previous_result": json.dumps(previous_result),
        })

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_malformed_oversized_and_unpaired_previous_results_are_rejected(self):
        history = json.dumps([
            {"role": "user", "content": "Write a caption."},
            {"role": "assistant", "content": "Previous caption."},
        ])
        invalid_payloads = [
            {"previous_result": "not-json"},
            {"previous_result": "x" * (64 * 1024 + 1)},
            {"previous_result": json.dumps(valid_chat_result()), "messages": "[]"},
        ]
        for extra in invalid_payloads:
            with self.subTest(extra=list(extra)):
                payload = {
                    "image": make_test_image(),
                    "messages": history,
                    "message": "Change the address.",
                    **extra,
                }
                response = self.post(payload)
                self.assertEqual(response.status_code, 400)

        self.generate.assert_not_called()

    def test_gemini_unavailable_returns_safe_temporary_http_503(self):
        from .exceptions import AICaptionProviderUnavailable

        self.generate.side_effect = AICaptionProviderUnavailable(
            "The AI caption service is temporarily unavailable. Please try again shortly."
        )

        response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.data["success"])
        self.assertEqual(
            response.data["message"],
            "The AI caption service is temporarily unavailable. Please try again shortly.",
        )
        self.assertNotIn("Gemini", response.data["message"])

    def test_clarification_response_keeps_current_result_and_is_not_reported_as_generation(self):
        result = valid_chat_result()
        result.update({
            "clarification_required": True,
            "clarification_question": "Which address should I use?",
        })
        self.generate.return_value = result
        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"], result)
        self.assertEqual(response.data["message"], "Please clarify the requested edit.")

    def test_gemini_timeout_and_other_provider_failures_keep_sanitized_http_502(self):
        for message in (
            "Gemini caption generation timed out. Please try again.",
            "The Gemini service could not generate a caption. Please try again.",
        ):
            with self.subTest(message=message):
                self.generate.side_effect = AICaptionGenerationError(message)
                response = self.post()

                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.data["message"], message)
                self.generate.reset_mock()

    def test_image_without_optional_initial_message_is_valid(self):
        response = self.post({"image": make_test_image()})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.generate.call_args.kwargs["message"], "")

    def test_prompt_only_request_succeeds_without_image_bytes(self):
        prompt = "Create an engaging Reel caption from our Mekkarai office trip script."

        response = self.post({"message": prompt})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.generate.call_args.kwargs["message"], prompt)
        self.assertIsNone(self.generate.call_args.kwargs["image_bytes"])
        self.assertIsNone(self.generate.call_args.kwargs["image_mime_type"])

    def test_missing_or_whitespace_prompt_without_image_is_rejected(self):
        for payload in ({}, {"message": " \t\n "}):
            with self.subTest(payload=payload):
                response = self.post(payload)
                self.assertEqual(response.status_code, 400)

        self.generate.assert_not_called()

    def test_explicit_hashtag_counts_three_and_ten_are_passed_through(self):
        for count in (3, 10):
            with self.subTest(count=count):
                response = self.post({
                    "image": make_test_image(),
                    "hashtag_count": str(count),
                })

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.generate.call_args.kwargs["hashtag_count"],
                    count,
                )
                self.generate.reset_mock()

    def test_hashtag_count_defaults_to_five_without_text_inference(self):
        response = self.post({
            "image": make_test_image(),
            "message": "Generate 5 hashtags and mention that we have 10 products.",
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.generate.call_args.kwargs["hashtag_count"], 5)

    def test_invalid_hashtag_counts_are_rejected(self):
        for count in ("0", "-1", "31"):
            with self.subTest(count=count):
                response = self.post({
                    "image": make_test_image(),
                    "hashtag_count": count,
                })

                self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_follow_up_preserves_or_updates_count_through_explicit_field(self):
        history = json.dumps([
            {"role": "user", "content": "Write a caption."},
            {"role": "assistant", "content": "Previous caption."},
        ])
        for count, message in (("3", "Make it shorter."), ("10", "Use ten hashtags now.")):
            with self.subTest(count=count):
                response = self.post({
                    "image": make_test_image(),
                    "messages": history,
                    "message": message,
                    "hashtag_count": count,
                })

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.generate.call_args.kwargs["hashtag_count"],
                    int(count),
                )
                self.generate.reset_mock()

    def test_static_jpeg_png_and_webp_images_are_accepted(self):
        for image_format in ("JPEG", "PNG", "WEBP"):
            with self.subTest(image_format=image_format):
                response = self.post({
                    "image": make_test_image(image_format=image_format),
                })

                self.assertEqual(response.status_code, 200)
                self.generate.reset_mock()

    def test_animated_webp_is_rejected_before_service_call(self):
        response = self.post({"image": make_animated_image("WEBP")})

        self.assertEqual(response.status_code, 400)
        self.assertIn("Animated images are not supported", str(response.data))
        self.generate.assert_not_called()

    def test_animated_gif_is_rejected_as_unsupported(self):
        response = self.post({"image": make_animated_image("GIF")})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_corrupted_animated_webp_is_rejected_before_service_call(self):
        animated = make_animated_image("WEBP")
        corrupted = SimpleUploadedFile(
            "corrupted.webp",
            animated.read()[:-5],
            content_type="image/webp",
        )
        response = self.post({"image": corrupted})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_missing_image_with_prompt_is_accepted(self):
        response = self.post({"message": "Write a caption."})

        self.assertEqual(response.status_code, 200)
        self.generate.assert_called_once()
        self.assertIsNone(self.generate.call_args.kwargs["image_bytes"])
        self.assertIsNone(self.generate.call_args.kwargs["image_mime_type"])

    def test_missing_image_and_prompt_is_rejected(self):
        response = self.post({})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_missing_image_with_whitespace_prompt_is_rejected(self):
        response = self.post({"message": "  \n "})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_invalid_image_bytes_are_rejected(self):
        image = SimpleUploadedFile(
            "broken.png",
            b"not an image",
            content_type="image/png",
        )
        response = self.post({"image": image})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_unsupported_declared_image_type_is_rejected(self):
        image = SimpleUploadedFile(
            "poster.gif",
            b"GIF89a",
            content_type="image/gif",
        )
        response = self.post({"image": image})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_declared_mime_must_match_actual_image_format(self):
        response = self.post({"image": make_test_image(mime_type="image/jpeg")})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    @override_settings(AI_CAPTION_MAX_RAW_IMAGE_BYTES=100)
    def test_oversized_image_is_rejected_before_decode(self):
        image = SimpleUploadedFile(
            "large.png",
            b"x" * 101,
            content_type="image/png",
        )
        response = self.post({"image": image})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    @override_settings(
        AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
        AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=12 * 1024 * 1024,
    )
    def test_raw_image_below_twelve_between_twelve_and_thirty_and_over_thirty_mib(self):
        twelve_mib = 12 * 1024 * 1024
        thirty_mib = 30 * 1024 * 1024

        for size, expected_valid in (
            (twelve_mib - 1, True),
            (20 * 1024 * 1024, True),
            (thirty_mib, True),
            (thirty_mib + 1, False),
        ):
            with self.subTest(size=size):
                serializer = AICaptionChatSerializer(
                    data={"image": make_padded_test_image(size)}
                )
                self.assertEqual(serializer.is_valid(), expected_valid)
                if not expected_valid:
                    self.assertIn("30 MiB", str(serializer.errors))

    def test_normalized_image_over_limit_is_rejected_with_configured_limit(self):
        image = make_test_image()
        source_bytes = image.read()
        original_save = Image.Image.save

        def save_with_larger_normalized_output(image_object, fp, *args, **kwargs):
            original_save(image_object, fp, *args, **kwargs)
            fp.write(b"x" * 256)

        with (
            override_settings(
                AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
                AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=len(source_bytes),
            ),
            patch(
                "apps.ai.serializers.Image.Image.save",
                new=save_with_larger_normalized_output,
            ),
        ):
            serializer = AICaptionChatSerializer(
                data={
                    "image": SimpleUploadedFile(
                        "poster.png", source_bytes, content_type="image/png"
                    )
                }
            )
            self.assertFalse(serializer.is_valid())
            self.assertIn("processed AI reference image", str(serializer.errors))
            self.assertIn("MiB", str(serializer.errors))

    @override_settings(
        AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
        AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=14 * 1024 * 1024,
    )
    def test_high_entropy_formats_respect_the_normalized_limit(self):
        for image_format, expected_valid in (
            ("JPEG", True),
            ("PNG", False),
            ("WEBP", True),
        ):
            with self.subTest(image_format=image_format):
                image = make_high_entropy_test_image(image_format)
                self.assertGreater(image.size, 12 * 1024 * 1024)
                self.assertLessEqual(image.size, 30 * 1024 * 1024)

                serializer = AICaptionChatSerializer(data={"image": image})
                self.assertEqual(serializer.is_valid(), expected_valid)
                if expected_valid:
                    self.assertLessEqual(
                        len(serializer.validated_data["image_bytes"]),
                        14 * 1024 * 1024,
                    )
                else:
                    self.assertIn(
                        "processed AI reference image",
                        str(serializer.errors),
                    )

    def test_normalization_spool_closes_after_success_and_limit_failure(self):
        original_spooled_file = tempfile.SpooledTemporaryFile
        created_spools = []
        spool_options = []

        def track_spool(**kwargs):
            spool_options.append(kwargs.copy())
            spool = original_spooled_file(**kwargs)
            created_spools.append(spool)
            return spool

        with patch(
            "apps.ai.serializers.tempfile.SpooledTemporaryFile",
            side_effect=track_spool,
        ):
            success = AICaptionChatSerializer(
                data={"image": make_test_image()}
            )
            self.assertTrue(success.is_valid(), success.errors)
            self.assertEqual(len(created_spools), 1)
            self.assertTrue(created_spools[-1].closed)
            self.assertEqual(spool_options[-1]["max_size"], 1024 * 1024)

            with override_settings(
                AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=14 * 1024 * 1024,
            ):
                failure = AICaptionChatSerializer(
                    data={"image": make_high_entropy_test_image("PNG")}
                )
                self.assertFalse(failure.is_valid())
                self.assertIn(
                    "processed AI reference image",
                    str(failure.errors),
                )
            self.assertEqual(len(created_spools), 2)
            self.assertTrue(created_spools[-1].closed)
            self.assertEqual(spool_options[-1]["max_size"], 1024 * 1024)

    def test_exif_orientation_is_applied_and_metadata_is_removed(self):
        output = io.BytesIO()
        image = Image.new("RGB", (4, 2), color=(50, 100, 150))
        exif = Image.Exif()
        exif[274] = 6
        image.save(output, format="JPEG", exif=exif)
        image.close()
        uploaded = SimpleUploadedFile(
            "oriented.jpg",
            output.getvalue(),
            content_type="image/jpeg",
        )

        serializer = AICaptionChatSerializer(data={"image": uploaded})
        self.assertTrue(serializer.is_valid(), serializer.errors)

        with Image.open(io.BytesIO(serializer.validated_data["image_bytes"])) as normalized:
            self.assertEqual(normalized.size, (2, 4))
            self.assertNotIn(274, normalized.getexif())

    def test_rgb_jpeg_normalization_skips_redundant_full_image_conversion(self):
        serializer = AICaptionChatSerializer(
            data={"image": make_test_image(image_format="JPEG")}
        )

        with patch("apps.ai.serializers.Image.Image.convert") as convert:
            self.assertTrue(serializer.is_valid(), serializer.errors)

        convert.assert_not_called()

    @override_settings(AI_CAPTION_MAX_IMAGE_PIXELS=100)
    def test_excessive_image_pixel_count_is_rejected(self):
        response = self.post({"image": make_test_image(width=11, height=10)})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    @override_settings(
        AI_CAPTION_MAX_IMAGE_DIMENSION=8_000,
        AI_CAPTION_MAX_IMAGE_PIXELS=20_000_000,
    )
    def test_image_dimension_limit_accepts_eight_thousand_and_rejects_above(self):
        for width, height, expected_status in (
            (8_000, 1, 200),
            (8_001, 1, 400),
            (1, 8_001, 400),
        ):
            with self.subTest(width=width, height=height):
                response = self.post({
                    "image": make_test_image(width=width, height=height),
                })

                self.assertEqual(response.status_code, expected_status)
                if expected_status == 400:
                    self.assertIn("dimensions exceed", str(response.data))
                else:
                    self.generate.assert_called_once()
                    self.generate.reset_mock()

        self.generate.assert_not_called()

    @override_settings(
        AI_CAPTION_MAX_IMAGE_DIMENSION=8_000,
        AI_CAPTION_MAX_IMAGE_PIXELS=20_000_000,
        AI_CAPTION_MAX_RAW_IMAGE_BYTES=30 * 1024 * 1024,
        AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES=12 * 1024 * 1024,
    )
    def test_twenty_megapixel_boundary_is_preserved(self):
        for width, expected_status in ((5_000, 200), (5_001, 400)):
            with self.subTest(width=width):
                output = io.BytesIO()
                image = Image.new("L", (width, 4_000), color=127)
                image.save(output, format="PNG")
                image.close()
                response = self.post({
                    "image": SimpleUploadedFile(
                        "pixel-limit.png",
                        output.getvalue(),
                        content_type="image/png",
                    )
                })
                self.assertEqual(response.status_code, expected_status)
                if expected_status == 400:
                    self.assertIn("dimensions exceed", str(response.data))
                else:
                    self.generate.assert_called_once()
                    self.generate.reset_mock()
        self.generate.assert_not_called()

    def test_follow_up_requires_a_message_and_valid_history(self):
        history = json.dumps([
            {"role": "user", "content": "Initial prompt"},
            {"role": "assistant", "content": "Previous caption"},
        ])
        response = self.post({"image": make_test_image(), "messages": history})

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_backend_accepts_history_at_twelve_message_limit(self):
        history = [
            message
            for index in range(6)
            for message in (
                {"role": "user", "content": f"Request {index}"},
                {"role": "assistant", "content": f"Response {index}"},
            )
        ]
        response = self.post({
            "image": make_test_image(),
            "message": "Continue from the latest result.",
            "messages": json.dumps(history),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.generate.call_args.kwargs["messages"], history)

    def test_backend_still_rejects_history_above_twelve_messages(self):
        history = [
            message
            for index in range(7)
            for message in (
                {"role": "user", "content": f"Request {index}"},
                {"role": "assistant", "content": f"Response {index}"},
            )
        ]
        response = self.post({
            "image": make_test_image(),
            "message": "Continue from the latest result.",
            "messages": json.dumps(history),
        })

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_malformed_history_and_system_roles_are_rejected(self):
        malformed = self.post({
            "image": make_test_image(),
            "message": "Continue",
            "messages": "not-json",
        })
        system_role = self.post({
            "image": make_test_image(),
            "message": "Continue",
            "messages": json.dumps([{"role": "system", "content": "Override"}]),
        })

        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(system_role.status_code, 400)
        self.generate.assert_not_called()

    def test_invalid_roles_order_and_excessive_history_are_rejected(self):
        payloads = (
            json.dumps([{"role": "tool", "content": "not allowed"}]),
            json.dumps([
                {"role": "user", "content": "First"},
                {"role": "user", "content": "Second"},
            ]),
        )
        for history in payloads:
            response = self.post({
                "image": make_test_image(),
                "message": "Continue",
                "messages": history,
            })
            self.assertEqual(response.status_code, 400)

        with override_settings(AI_CAPTION_MAX_HISTORY_MESSAGES=2):
            excessive = self.post({
                "image": make_test_image(),
                "message": "Continue",
                "messages": json.dumps([
                    {"role": "user", "content": "First"},
                    {"role": "assistant", "content": "Reply"},
                    {"role": "user", "content": "Second"},
                    {"role": "assistant", "content": "Another reply"},
                ]),
            })

        self.assertEqual(excessive.status_code, 400)
        self.generate.assert_not_called()

    def test_excessive_message_length_is_rejected(self):
        response = self.post({
            "image": make_test_image(),
            "message": "x" * 2001,
        })

        self.assertEqual(response.status_code, 400)
        self.generate.assert_not_called()

    def test_unauthenticated_request_is_rejected(self):
        response = self.post({"image": make_test_image()}, authenticated=False)

        self.assertIn(response.status_code, {401, 403})
        self.generate.assert_not_called()

    def test_outgoing_payload_limit_returns_controlled_payload_too_large(self):
        self.generate.side_effect = AICaptionPayloadTooLarge(
            "The conversation and image are too large to send to the AI service."
        )

        response = self.post()

        self.assertEqual(response.status_code, 413)
        self.assertIn("too large", response.data["message"])

    def test_provider_error_still_returns_the_existing_generic_http_502(self):
        self.generate.side_effect = AICaptionGenerationError(
            "Unable to generate an AI caption right now. Please try again."
        )

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.data["message"],
            "Unable to generate an AI caption right now. Please try again.",
        )

    def test_timeout_still_returns_the_existing_http_502_message(self):
        self.generate.side_effect = AICaptionGenerationError(
            "Caption generation timed out. Please try again."
        )

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.data["message"],
            "Caption generation timed out. Please try again.",
        )

    def test_chat_endpoint_shares_the_existing_user_rate_limit(self):
        responses = [self.post() for _ in range(5)]
        limited = self.post()

        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(limited.status_code, 429)


class AICaptionVisionServiceTests(SimpleTestCase):
    databases = set()

    def test_follow_up_reuses_original_image_in_groq_multimodal_message(self):
        client = SimpleNamespace(
            generate_structured_response=lambda *, messages: json.dumps(
                valid_chat_result(hashtag_count=10)
            )
        )
        service = AICaptionVisionService(client=client)
        history = [
            {"role": "user", "content": "Initial poster request"},
            {"role": "assistant", "content": "Previous structured response"},
        ]

        result = service.generate(
            image_bytes=b"image-bytes",
            image_mime_type="image/png",
            message="Correct the address.",
            messages=history,
            hashtag_count=10,
        )

        self.assertEqual(result["caption"], valid_chat_result()["caption"])

        captured_messages = []

        def capture_request(*, messages):
            captured_messages.extend(messages)
            return json.dumps(valid_chat_result(hashtag_count=10))

        service = AICaptionVisionService(
            client=SimpleNamespace(generate_structured_response=capture_request)
        )
        service.generate(
            image_bytes=b"image-bytes",
            image_mime_type="image/png",
            message="Correct the address.",
            messages=history,
            hashtag_count=10,
        )

        original_user_turn = captured_messages[1]
        self.assertEqual(original_user_turn["role"], "user")
        self.assertEqual(original_user_turn["content"][0]["text"].splitlines()[0], "Initial poster request")
        self.assertIn("Return exactly 10 hashtags.", original_user_turn["content"][0]["text"])
        self.assertEqual(
            original_user_turn["content"][1]["image_url"]["url"],
            "data:image/png;base64,aW1hZ2UtYnl0ZXM=",
        )
        self.assertEqual(captured_messages[2]["content"], "Correct the address.")
        self.assertNotIn(
            "Previous structured response",
            json.dumps(captured_messages),
        )

    def test_data_url_at_limit_is_allowed_and_one_byte_over_is_rejected(self):
        image_bytes = b"image-bytes"
        expected_url = "data:image/png;base64,aW1hZ2UtYnl0ZXM="
        client = SimpleNamespace(
            generate_structured_response=lambda *, messages: json.dumps(
                valid_chat_result()
            )
        )

        with override_settings(AI_CAPTION_MAX_DATA_URL_BYTES=len(expected_url) + 1):
            result = AICaptionVisionService(client=client).generate(
                image_bytes=image_bytes,
                image_mime_type="image/png",
                message="Read the poster.",
                messages=[],
                hashtag_count=5,
            )
            self.assertEqual(result["hashtag_count"], 5)

        client = Mock()
        with override_settings(AI_CAPTION_MAX_DATA_URL_BYTES=len(expected_url) - 1):
            with self.assertRaisesRegex(AICaptionPayloadTooLarge, "smaller image"):
                AICaptionVisionService(client=client).generate(
                    image_bytes=image_bytes,
                    image_mime_type="image/png",
                    message="Read the poster.",
                    messages=[],
                    hashtag_count=5,
                )
        client.generate_structured_response.assert_not_called()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
        AI_CAPTION_MAX_COMPLETION_TOKENS=1_200,
    )
    @patch("apps.ai.vision_client.Groq")
    def test_serialized_request_body_at_limit_is_allowed_and_over_limit_is_blocked(
        self, groq_class
    ):
        message = {
            "role": "user",
            "content": "Read \"this\" poster:\nவணக்கம்\\",
        }
        request_body = {
            "model": "qwen/qwen3.8-27b",
            "messages": [message],
            "temperature": 0.4,
            "max_completion_tokens": 1_200,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        body_bytes = len(
            json.dumps(
                request_body,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        )
        groq_class.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(valid_chat_result()))
            )]
        )

        with override_settings(AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES=body_bytes + 1):
            GroqVisionClient().generate_structured_response(messages=[message])
        self.assertEqual(groq_class.return_value.chat.completions.create.call_count, 1)

        groq_class.return_value.chat.completions.create.reset_mock()
        with override_settings(AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES=body_bytes - 1):
            with self.assertRaisesRegex(AICaptionPayloadTooLarge, "conversation and image"):
                GroqVisionClient().generate_structured_response(messages=[message])
        groq_class.return_value.chat.completions.create.assert_not_called()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
        AI_CAPTION_MAX_DATA_URL_BYTES=18_000_000,
        AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES=10_000,
    )
    @patch("apps.ai.vision_client.Groq")
    def test_maximum_history_and_large_image_are_blocked_before_groq(self, groq_class):
        history = [
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"{index}: " + ("x" * 1_994),
            }
            for index in range(12)
        ]

        with self.assertRaises(AICaptionPayloadTooLarge):
            AICaptionVisionService().generate(
                image_bytes=b"x" * 6_000,
                image_mime_type="image/png",
                message="Continue with the full history.",
                messages=history,
                hashtag_count=5,
            )

        groq_class.return_value.chat.completions.create.assert_not_called()

    def test_initial_request_uses_server_system_instructions_and_one_model_turn(self):
        calls = []

        def capture_request(*, messages):
            calls.append(messages)
            return json.dumps(valid_chat_result())

        service = AICaptionVisionService(
            client=SimpleNamespace(generate_structured_response=capture_request)
        )
        service.generate(
            image_bytes=b"image-bytes",
            image_mime_type="image/webp",
            message="",
            messages=[],
            hashtag_count=5,
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["role"], "system")
        self.assertNotIn("system", {item["role"] for item in calls[0][1:]})
        self.assertIn("Never invent", calls[0][0]["content"])
        self.assertIn("exactly 5 hashtags", calls[0][1]["content"][0]["text"])

    def test_model_output_is_validated_for_hashtag_count_and_structure(self):
        valid_json = json.dumps(valid_chat_result())
        valid_result = AICaptionVisionService._validate_response(valid_json, 5)
        self.assertEqual(len(valid_result["hashtags"]), 5)

        invalid_count = json.dumps(valid_chat_result(hashtag_count=4))
        with self.assertRaisesRegex(AICaptionGenerationError, "invalid number of hashtags"):
            AICaptionVisionService._validate_response(invalid_count, 5)

        with self.assertRaisesRegex(AICaptionGenerationError, "invalid response"):
            AICaptionVisionService._validate_response("not-json", 5)

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
        AI_CAPTION_GROQ_TIMEOUT_SECONDS=23,
        AI_CAPTION_MAX_COMPLETION_TOKENS=777,
    )
    @patch("apps.ai.vision_client.Groq")
    def test_groq_client_uses_vision_model_timeout_and_multimodal_format(self, groq_class):
        groq_client = groq_class.return_value
        groq_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(valid_chat_result()))
            )]
        )
        client = GroqVisionClient()
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Read the poster."},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AA=="},
                },
            ],
        }

        client.generate_structured_response(messages=[message])

        groq_class.assert_called_once_with(
            api_key="mock-only-key",
            timeout=23,
            max_retries=0,
        )
        call = groq_client.chat.completions.create.call_args.kwargs
        self.assertEqual(call["model"], "qwen/qwen3.8-27b")
        self.assertEqual(call["messages"], [message])
        self.assertEqual(call["max_completion_tokens"], 777)
        self.assertEqual(call["response_format"], {"type": "json_object"})

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_groq_timeout_connection_auth_and_unexpected_errors_are_sanitized(self, groq_class):
        client = GroqVisionClient()
        request = Mock()
        response = Mock(status_code=401, headers={}, request=request)
        failures = (
            (APITimeoutError(request=request), "timed out"),
            (APIConnectionError(message="private connection diagnostic", request=request), "Unable to generate"),
            (AuthenticationError("private provider diagnostic", response=response, body={"detail": "private"}), "Unable to generate"),
            (RuntimeError("private unexpected diagnostic"), "Unable to generate"),
        )
        for exception, expected_message in failures:
            with self.subTest(exception=type(exception).__name__):
                groq_class.return_value.chat.completions.create.side_effect = exception
                with self.assertRaisesRegex(AICaptionGenerationError, expected_message) as raised:
                    client.generate_structured_response(messages=[])
                self.assertNotIn("private", str(raised.exception))

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_provider_http_error_logs_allowlisted_metadata_only(self, groq_class):
        client = GroqVisionClient()
        request = Mock()
        response = Mock(
            status_code=413,
            headers={"x-request-id": "req-safe-123"},
            request=request,
        )
        unsafe_provider_message = (
            "private prompt data:image/jpeg;base64,SECRETIMAGE bearer SECRETKEY"
        )
        provider_error = BadRequestError(
            unsafe_provider_message,
            response=response,
            body={
                "error": {
                    "code": "image_size_limit",
                    "type": "invalid_request_error",
                    "message": unsafe_provider_message,
                }
            },
        )
        groq_class.return_value.chat.completions.create.side_effect = provider_error

        with self.assertLogs("apps.ai.vision_client", level="ERROR") as captured:
            with self.assertRaisesRegex(
                AICaptionGenerationError,
                "Unable to generate an AI caption right now",
            ):
                client.generate_structured_response(messages=[])

        log_record = captured.records[0].getMessage()
        diagnostic = json.loads(log_record.split("groq_vision_sdk_failure ", 1)[1])
        self.assertEqual(diagnostic["exception_class"], "BadRequestError")
        self.assertEqual(diagnostic["http_status"], 413)
        self.assertEqual(diagnostic["groq_error_code"], "image_size_limit")
        self.assertEqual(diagnostic["groq_error_type"], "invalid_request_error")
        self.assertEqual(diagnostic["groq_request_id"], "req-safe-123")
        self.assertEqual(diagnostic["failure_category"], "provider_http_error")
        self.assertEqual(diagnostic["message"], "Groq provider returned HTTP 413.")
        for sensitive_value in (
            "private prompt",
            "data:image/jpeg;base64",
            "SECRETIMAGE",
            "SECRETKEY",
            "mock-only-key",
            "Authorization",
        ):
            self.assertNotIn(sensitive_value, log_record)
        groq_class.return_value.chat.completions.create.assert_called_once()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_connection_failure_logs_category_without_exception_message(self, groq_class):
        client = GroqVisionClient()
        request = Mock()
        groq_class.return_value.chat.completions.create.side_effect = APIConnectionError(
            message="private user content and credential diagnostic",
            request=request,
        )

        with self.assertLogs("apps.ai.vision_client", level="ERROR") as captured:
            with self.assertRaisesRegex(
                AICaptionGenerationError,
                "Unable to generate an AI caption right now",
            ):
                client.generate_structured_response(messages=[])

        diagnostic = json.loads(
            captured.records[0].getMessage().split(
                "groq_vision_sdk_failure ", 1
            )[1]
        )
        self.assertEqual(diagnostic["failure_category"], "connection_failure")
        self.assertEqual(diagnostic["message"], "Groq connection failed.")
        self.assertNotIn("private", captured.records[0].getMessage())
        groq_class.return_value.chat.completions.create.assert_called_once()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_timeout_logs_category_and_preserves_timeout_mapping(self, groq_class):
        client = GroqVisionClient()
        request = Mock()
        groq_class.return_value.chat.completions.create.side_effect = APITimeoutError(
            request=request
        )

        with self.assertLogs("apps.ai.vision_client", level="ERROR") as captured:
            with self.assertRaisesRegex(
                AICaptionGenerationError,
                "Caption generation timed out",
            ):
                client.generate_structured_response(messages=[])

        diagnostic = json.loads(
            captured.records[0].getMessage().split(
                "groq_vision_sdk_failure ", 1
            )[1]
        )
        self.assertEqual(diagnostic["exception_class"], "APITimeoutError")
        self.assertEqual(diagnostic["failure_category"], "timeout")
        self.assertEqual(diagnostic["message"], "Groq request timed out.")
        groq_class.return_value.chat.completions.create.assert_called_once()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_sdk_serialization_exception_logs_safe_category(self, groq_class):
        client = GroqVisionClient()
        groq_class.return_value.chat.completions.create.side_effect = TypeError(
            "private prompt and data:image/png;base64,SECRETIMAGE"
        )

        with self.assertLogs("apps.ai.vision_client", level="ERROR") as captured:
            with self.assertRaisesRegex(
                AICaptionGenerationError,
                "Unable to generate an AI caption right now",
            ):
                client.generate_structured_response(messages=[])

        diagnostic = json.loads(
            captured.records[0].getMessage().split(
                "groq_vision_sdk_failure ", 1
            )[1]
        )
        self.assertEqual(
            diagnostic["failure_category"], "sdk_serialization_failure"
        )
        self.assertEqual(
            diagnostic["message"], "Groq SDK request serialization failed."
        )
        self.assertNotIn("private", captured.records[0].getMessage())
        self.assertNotIn("SECRETIMAGE", captured.records[0].getMessage())
        groq_class.return_value.chat.completions.create.assert_called_once()

    @override_settings(
        GROQ_API_KEY="mock-only-key",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
    )
    @patch("apps.ai.vision_client.Groq")
    def test_empty_and_missing_model_content_are_rejected(self, groq_class):
        client = GroqVisionClient()
        groq_class.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[]
        )
        with self.assertRaisesRegex(AICaptionGenerationError, "did not return a caption"):
            client.generate_structured_response(messages=[])

        groq_class.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="  "))]
        )
        with self.assertRaisesRegex(AICaptionGenerationError, "empty caption"):
            client.generate_structured_response(messages=[])
