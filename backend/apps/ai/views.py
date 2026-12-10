import time
import uuid

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.responses import error_response, success_response
from apps.common.throttles import RedisRateThrottle

from .exceptions import (
    AICaptionGenerationError,
    AICaptionPayloadTooLarge,
    AICaptionProviderUnavailable,
)
from .serializers import AICaptionChatSerializer, AICaptionGenerateSerializer
from .services import AICaptionService
from .gemini_service import GeminiCaptionService
from .gemini_client import _log_performance, diagnostic_request_context
from .idempotency import (
    IdempotencyPayloadConflict,
    IdempotencyRequestInProgress,
    InvalidIdempotencyKey,
    caption_payload_digest,
    claim_caption_request,
    mark_caption_request_completed,
    mark_caption_request_failed,
    normalize_idempotency_key,
)


class AICaptionGenerateRateThrottle(RedisRateThrottle):
    """Apply the configured minute and daily limits to authenticated users."""

    scope = "ai_caption_generate"


class AICaptionGenerateAPIView(APIView):
    """
    Generate AI-powered social media caption suggestions.
    """

    permission_classes = [
        IsAuthenticated,
    ]
    throttle_classes = [AICaptionGenerateRateThrottle]

    def post(self, request):
        serializer = AICaptionGenerateSerializer(
            data=request.data,
        )

        serializer.is_valid(
            raise_exception=True,
        )

        validated_data = serializer.validated_data

        service = AICaptionService()

        captions = service.generate_captions(
            prompt=validated_data.get(
                "prompt",
                "",
            ),
            tone=validated_data["tone"],
            length=validated_data["length"],
            include_emoji=validated_data["include_emoji"],
            include_hashtags=validated_data["include_hashtags"],
            include_cta=validated_data["include_cta"],
        )

        titles = [
            "Professional",
            "Engaging",
            "Promotional",
        ]

        suggestions = [
            {
                "id": index + 1,
                "title": titles[index],
                "caption": caption,
            }
            for index, caption in enumerate(captions)
        ]

        return success_response(
            data=suggestions,
            message="AI captions generated successfully.",
            status_code=status.HTTP_200_OK,
        )


class AICaptionChatAPIView(APIView):
    """Generate one image-aware caption turn using the shared AI quota."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [AICaptionGenerateRateThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        started = time.perf_counter()
        http_status = None
        outcome = "failure"
        request_id = uuid.uuid4().hex
        with diagnostic_request_context(request_id):
            try:
                response = self._post(request)
                http_status = response.status_code
                outcome = "success" if http_status < 400 else "failure"
                return response
            except Exception as exc:
                status_code = getattr(exc, "status_code", None)
                http_status = status_code if isinstance(status_code, int) else None
                raise
            finally:
                _log_performance(
                    operation="endpoint_processing",
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                    failure_category=outcome,
                    http_status=http_status,
                )

    def _post(self, request):
        serializer = AICaptionChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        supplied_key = request.headers.get("Idempotency-Key")
        if supplied_key is None or not supplied_key.strip():
            # Keep compatibility for older API clients. The first-party
            # assistant always supplies a key for retry-safe requests.
            return self._generate_response(data)
        try:
            key = normalize_idempotency_key(supplied_key.strip())
        except InvalidIdempotencyKey:
            return error_response(
                message="A valid Idempotency-Key header is required for this request.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            record, outcome = claim_caption_request(
                user=request.user,
                key=key,
                payload_digest=caption_payload_digest(data),
            )
        except IdempotencyPayloadConflict:
            return error_response(
                message="This idempotency key is already associated with a different caption request.",
                status_code=status.HTTP_409_CONFLICT,
            )
        except IdempotencyRequestInProgress:
            return error_response(
                message="This caption request is still processing. Retry the same request shortly to retrieve its result.",
                status_code=status.HTTP_409_CONFLICT,
            )

        if outcome == "completed":
            # Replay only successful responses; callers receive the same
            # response envelope as the original request.
            return Response(record.response_data, status=status.HTTP_200_OK)

        try:
            response = self._generate_response(data)
        except Exception:
            mark_caption_request_failed(record)
            raise

        if response.status_code < 400:
            mark_caption_request_completed(record, response.data)
        else:
            # A failure can be retried with the same key after this response.
            mark_caption_request_failed(record)
        return response

    @staticmethod
    def _generate_response(data):
        try:
            result = GeminiCaptionService().generate(
                image_bytes=data["image_bytes"],
                image_mime_type=data["image_mime_type"],
                images=data.get("normalized_images"),
                message=data["message"],
                messages=data["messages"],
                hashtag_count=data["hashtag_count"],
                previous_result=data.get("previous_result"),
            )
        except AICaptionPayloadTooLarge as exc:
            return error_response(
                message=str(exc),
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        except AICaptionProviderUnavailable as exc:
            return error_response(
                message=str(exc),
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except AICaptionGenerationError as exc:
            # Provider diagnostics remain server-side; this response contains
            # only the service's sanitized, user-facing message.
            return error_response(
                message=str(exc),
                status_code=status.HTTP_502_BAD_GATEWAY,
            )

        return success_response(
            data=result,
            message=(
                "Please clarify the requested edit."
                if result.get("clarification_required")
                else "AI caption generated successfully."
            ),
            status_code=status.HTTP_200_OK,
        )
