from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from PIL import Image, ImageCms

from apps.integrations.instagram.exceptions import InstagramAPIError
from apps.posts.instagram_story_image import (
    CHUNK_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_OUTPUT_EDGE,
    StoryImageDerivative,
    prepare_instagram_story_image,
    publish_instagram_image_story,
    verify_public_story_image,
)
from apps.posts.models import PostMediaStorageProvider
from apps.posts.publishing.exceptions import (
    MediaProcessingPending,
    ProviderPublishingError,
    PublishingValidationError,
)
from apps.posts.publishing.meta import MetaPublisher


def image_bytes(fmt="JPEG", size=(120, 90), noisy=False):
    if noisy:
        image = Image.effect_noise(size, 100)
    else:
        image = Image.new("RGB", size, (100, 150, 200))
    try:
        result = BytesIO()
        image.save(result, fmt, **({"quality": 99} if fmt == "JPEG" else {}))
        return result.getvalue()
    finally:
        image.close()


class TrackedStream(BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class CloudFile:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.file = None
        self.url = "https://media.example/original.png"

    def open(self, mode):
        self.file = TrackedStream(self.data)

    def close(self):
        if self.file is not None:
            self.file.close()


class InstagramStoryPreparationTests(SimpleTestCase):
    def prepare(self, data, mime, *, cloudinary=False):
        media = SimpleNamespace(
            storage_provider=(PostMediaStorageProvider.CLOUDINARY if cloudinary
                              else PostMediaStorageProvider.R2),
            r2_object_key="original/test",
            file_size=len(data),
            mime_type=mime,
        )
        stream = TrackedStream(data)
        if cloudinary:
            media.file = CloudFile(data)
        return media, stream

    def check_derivative(self, data, mime, *, cloudinary=False):
        media, stream = self.prepare(data, mime, cloudinary=cloudinary)
        reader = SimpleNamespace(stream=stream, close=stream.close)
        with patch("apps.posts.media_access.R2MediaStorage") as storage:
            storage.return_value.open_file.return_value = reader
            with prepare_instagram_story_image(media) as derivative:
                self.assertIsNotNone(derivative)
                path = derivative.path
                self.assertLessEqual(derivative.size, MAX_OUTPUT_BYTES)
                with Image.open(path) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertLessEqual(max(image.size), MAX_OUTPUT_EDGE)
                    image.load()
            self.assertFalse(path.exists())
        if cloudinary:
            stream = media.file.file
        self.assertTrue(stream.closed)
        self.assertTrue(all(size == CHUNK_BYTES for size in stream.read_sizes))

    def test_small_jpeg_keeps_original(self):
        data = image_bytes()
        media, stream = self.prepare(data, "image/jpeg")
        with patch("apps.posts.media_access.R2MediaStorage") as storage:
            storage.return_value.open_file.return_value = SimpleNamespace(
                stream=stream, close=stream.close
            )
            with prepare_instagram_story_image(media) as derivative:
                self.assertIsNone(derivative)

    def test_20mp_oversized_jpeg(self):
        data = image_bytes(size=(5000, 4000), noisy=True)
        self.assertGreater(len(data), 8_000_000)
        self.check_derivative(data, "image/jpeg")

    def test_50mp_jpeg_is_bounded(self):
        self.check_derivative(image_bytes(size=(10000, 5000)), "image/jpeg")

    def test_png_cloudinary_is_converted_and_streamed(self):
        self.check_derivative(image_bytes("PNG"), "image/png", cloudinary=True)

    def test_orientation_is_applied_and_metadata_removed(self):
        with Image.new("RGB", (120, 90), "red") as image:
            exif = image.getexif()
            exif[274] = 6
            output = BytesIO()
            image.save(output, "JPEG", exif=exif)
        data = output.getvalue()
        media, stream = self.prepare(data, "image/jpeg")
        with patch("apps.posts.media_access.R2MediaStorage") as storage:
            storage.return_value.open_file.return_value = SimpleNamespace(
                stream=stream, close=stream.close
            )
            with prepare_instagram_story_image(media) as derivative:
                with Image.open(derivative.path) as result:
                    self.assertEqual(result.size, (90, 120))
                    self.assertNotIn(274, result.getexif())

    def test_transparent_profiled_png_produces_rgb_jpeg(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        with Image.new("RGBA", (120, 90), (255, 0, 0, 128)) as image:
            output = BytesIO()
            image.save(output, "PNG", icc_profile=profile)
        data = output.getvalue()
        media, stream = self.prepare(data, "image/png")
        with patch("apps.posts.media_access.R2MediaStorage") as storage:
            storage.return_value.open_file.return_value = SimpleNamespace(
                stream=stream, close=stream.close
            )
            with prepare_instagram_story_image(media) as derivative:
                with Image.open(derivative.path) as result:
                    self.assertEqual(result.mode, "RGB")
                    self.assertEqual(result.format, "JPEG")

    def test_invalid_and_mismatched_images_fail(self):
        for data, mime in ((b"not an image", "image/jpeg"), (image_bytes("PNG"), "image/jpeg")):
            media, stream = self.prepare(data, mime)
            with patch("apps.posts.media_access.R2MediaStorage") as storage:
                storage.return_value.open_file.return_value = SimpleNamespace(
                    stream=stream, close=stream.close
                )
                with self.assertRaises(PublishingValidationError):
                    with prepare_instagram_story_image(media):
                        self.fail("Invalid image accepted")

    def test_pixel_limit_rejects_before_decode(self):
        data = image_bytes(size=(120, 90))
        media, stream = self.prepare(data, "image/jpeg")
        with (
            patch("apps.posts.media_access.R2MediaStorage") as storage,
            patch("apps.posts.instagram_story_image.MAX_SOURCE_PIXELS", 100),
        ):
            storage.return_value.open_file.return_value = SimpleNamespace(
                stream=stream, close=stream.close
            )
            with self.assertRaisesRegex(PublishingValidationError, "60 megapixel"):
                with prepare_instagram_story_image(media):
                    self.fail("Oversized image accepted")

    def test_public_check_rejects_wrong_type_or_size(self):
        response = Mock()
        response.status_code = 200
        response.headers = {"Content-Type": "image/png", "Content-Length": "123"}
        with patch("apps.posts.instagram_story_image.requests.get") as get:
            get.return_value.__enter__ = Mock(return_value=response)
            get.return_value.__exit__ = Mock(return_value=False)
            with self.assertRaises(PublishingValidationError):
                verify_public_story_image("https://media.example/story.jpg", 123)
            get.assert_called_once()


class InstagramStoryPublishingTests(SimpleTestCase):
    def setUp(self):
        self.target = SimpleNamespace(
            pk="target-1", provider_container_id="", provider_state={"other": "keep"},
            save=Mock(),
        )
        self.api = Mock()
        self.api.graph_post.return_value = {"id": "container-1"}
        self.api.graph_get.return_value = {"status_code": "FINISHED"}
        self.media = SimpleNamespace()

    def publish(self):
        return publish_instagram_image_story(
            api=self.api, token="test-token", account_id="ig-1", target=self.target,
            media=self.media, original_url=lambda: "https://media.example/original.jpg",
        )

    @patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
           return_value=nullcontext(None))
    def test_original_request_and_resume(self, prepare):
        with self.assertRaises(MediaProcessingPending):
            self.publish()
        self.api.graph_post.assert_called_once_with(
            "ig-1/media", access_token="test-token",
            data={"image_url": "https://media.example/original.jpg", "media_type": "STORIES"},
        )
        self.assertEqual(self.target.provider_container_id, "container-1")
        self.assertEqual(self.target.provider_state["other"], "keep")
        self.api.graph_post.return_value = {"id": "published-1"}
        self.assertEqual(self.publish()["external_post_id"], "published-1")
        self.assertEqual(prepare.call_count, 1)
        self.api.graph_post.assert_called_with(
            "ig-1/media_publish", access_token="test-token", data={"creation_id": "container-1"}
        )

    def test_optimization_failure_never_falls_back(self):
        with patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
                   side_effect=PublishingValidationError("Invalid")):
            with self.assertRaises(PublishingValidationError):
                self.publish()
        self.api.graph_post.assert_not_called()

    @patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
           return_value=nullcontext(None))
    def test_code_two_and_missing_id_never_publish_or_recreate(self, prepare):
        for failure in (
            InstagramAPIError("failed", status_code=500, error_payload={"error": {"code": 2}}),
            None,
        ):
            with self.subTest(failure=type(failure).__name__):
                self.target.provider_state = {}
                self.api.reset_mock()
                self.api.graph_post.side_effect = failure
                self.api.graph_post.return_value = {}
                with self.assertRaises(ProviderPublishingError) as caught:
                    self.publish()
                self.assertTrue(caught.exception.ambiguous_media_publish)
                with self.assertRaises(ProviderPublishingError):
                    self.publish()
                self.api.graph_post.assert_called_once()
                self.api.graph_get.assert_not_called()

    def test_publish_ambiguity_never_replays(self):
        self.target.provider_container_id = "container-1"
        self.api.graph_post.side_effect = InstagramAPIError(
            "failed", status_code=500, error_payload={"error": {"code": 2}}
        )
        with self.assertRaises(ProviderPublishingError):
            self.publish()
        with self.assertRaises(ProviderPublishingError):
            self.publish()
        self.api.graph_post.assert_called_once()

    @patch("apps.posts.instagram_story_image.time.sleep")
    def test_status_code_two_retries_only_read(self, sleep):
        self.target.provider_container_id = "container-1"
        error = InstagramAPIError("failed", status_code=500, error_payload={"error": {"code": 2}})
        self.api.graph_get.side_effect = [error, error, error]
        with self.assertRaises(ProviderPublishingError):
            self.publish()
        self.assertEqual(self.api.graph_get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.api.graph_post.assert_not_called()

    @patch("apps.posts.instagram_story_image.time.sleep")
    def test_status_retry_respects_long_retry_after(self, sleep):
        self.target.provider_container_id = "container-1"
        error = InstagramAPIError("failed", status_code=429, error_payload={"error": {"code": 2}})
        error.retry_after = "60"
        self.api.graph_get.side_effect = error
        with self.assertRaises(ProviderPublishingError):
            self.publish()
        self.api.graph_get.assert_called_once()
        self.api.graph_post.assert_not_called()
        sleep.assert_not_called()

    @patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
           return_value=nullcontext(None))
    def test_explicit_image_url_rejection_can_retry(self, prepare):
        self.api.graph_post.side_effect = InstagramAPIError(
            "rejected", status_code=400, error_payload={"error": {"code": 9004}}
        )
        with self.assertRaises(MediaProcessingPending):
            self.publish()
        self.assertEqual(self.target.provider_state["instagram_story_image"], {})
        self.assertFalse(self.target.provider_container_id)

    def test_real_preparation_does_not_mask_ambiguous_creation(self):
        data = image_bytes()
        media = SimpleNamespace(
            storage_provider=PostMediaStorageProvider.R2, r2_object_key="original/test.jpg",
            file_size=len(data), mime_type="image/jpeg",
        )
        stream = TrackedStream(data)
        self.api.graph_post.side_effect = InstagramAPIError(
            "failed", status_code=500, error_payload={"error": {"code": 2}}
        )
        with patch("apps.posts.media_access.R2MediaStorage") as storage:
            storage.return_value.open_file.return_value = SimpleNamespace(
                stream=stream, close=stream.close
            )
            with self.assertRaises(ProviderPublishingError) as caught:
                publish_instagram_image_story(
                    api=self.api, token="test-token", account_id="ig-1", target=self.target,
                    media=media, original_url=lambda: "https://media.example/original.jpg",
                )
        self.assertTrue(caught.exception.ambiguous_media_publish)
        self.api.graph_post.assert_called_once()

    def test_staging_failure_prevents_creation_and_cleans_up(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "story.jpg"
            path.write_bytes(b"jpeg")
            with (
                patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
                      return_value=nullcontext(StoryImageDerivative(path, 4))),
                patch("apps.posts.instagram_story_image.R2MediaStorage") as storage,
                patch("apps.posts.instagram_story_image.verify_public_story_image",
                      side_effect=PublishingValidationError("Unavailable")),
            ):
                with self.assertRaises(PublishingValidationError):
                    self.publish()
                storage.return_value.delete.assert_called_once()
                self.api.graph_post.assert_not_called()

    def test_in_progress_does_not_publish(self):
        self.target.provider_container_id = "container-1"
        self.api.graph_get.return_value = {"status_code": "IN_PROGRESS"}
        with self.assertRaises(MediaProcessingPending):
            self.publish()
        self.api.graph_post.assert_not_called()

    def test_derivative_staged_and_removed_after_publication(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "story.jpg"
            path.write_bytes(b"jpeg")
            derivative = StoryImageDerivative(path, 4)
            with (
                patch("apps.posts.instagram_story_image.prepare_instagram_story_image",
                      return_value=nullcontext(derivative)),
                patch("apps.posts.instagram_story_image.R2MediaStorage") as storage,
                patch("apps.posts.instagram_story_image.verify_public_story_image") as verify,
            ):
                storage.return_value.public_url.return_value = "https://media.example/story.jpg"
                with self.assertRaises(MediaProcessingPending):
                    self.publish()
                storage.return_value.upload_file.assert_called_once()
                verify.assert_called_once_with("https://media.example/story.jpg", 4)
                storage.return_value.delete.assert_not_called()
                self.api.graph_post.return_value = {"id": "published"}
                self.publish()
                storage.return_value.delete.assert_called_once()

    def test_published_container_never_republishes(self):
        self.target.provider_container_id = "container-1"
        self.target.provider_state = {"instagram_story_image": {"phase": "publishing"}}
        self.api.graph_get.return_value = {"status_code": "PUBLISHED"}
        self.assertEqual(self.publish()["external_post_id"], "")
        self.api.graph_post.assert_not_called()


class InstagramStoryRoutingTests(SimpleTestCase):
    @patch("apps.posts.publishing.meta.get_active_instagram_credential")
    @patch("apps.posts.publishing.meta.decrypt_instagram_token", return_value="token")
    @patch("apps.posts.publishing.meta.InstagramAPIClient")
    def test_feed_does_not_use_story_helper(self, client, decrypt, credential):
        credential.return_value = SimpleNamespace(encrypted_access_token="encrypted")
        client.return_value.graph_post.side_effect = [{"id": "container"}, {"id": "post"}]
        client.return_value.graph_get.return_value = {"status_code": "FINISHED"}
        target = SimpleNamespace(
            content_type="POST", provider_container_id="", save=Mock(),
            social_account=SimpleNamespace(platform_account_id="ig"),
            post=SimpleNamespace(caption="caption"),
        )
        media = SimpleNamespace(
            media_type="IMAGE", mime_type="image/jpeg",
            media_access=SimpleNamespace(url="https://media.example/original.jpg"),
        )
        with (
            patch.object(MetaPublisher, "_media", return_value=[media]),
            patch("apps.posts.publishing.meta.publish_instagram_image_story") as story,
        ):
            self.assertEqual(MetaPublisher().publish_instagram(post_platform=target)["external_post_id"], "post")
        story.assert_not_called()
