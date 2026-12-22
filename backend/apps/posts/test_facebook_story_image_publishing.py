import random
import tempfile
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from PIL import Image

from apps.integrations.meta.exceptions import MetaAPIError
from apps.posts.facebook_image_optimization import (
    DOWNLOAD_CHUNK_BYTES,
    FacebookImageOptimizationError,
)
from apps.posts.models import PostMediaStorageProvider
from apps.posts.publishing.exceptions import MediaProcessingPending, ProviderPublishingError
from apps.posts.publishing.meta import MetaPublisher


class _TrackedStream(BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class _CloudinaryFile:
    url = "https://media.example/original.png"

    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.file = None

    def open(self, mode):
        self.file = _TrackedStream(self.data)
        return self

    def close(self):
        if self.file:
            self.file.close()


@override_settings(
    FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES=50_000,
    MEDIA_UPLOAD_MAX_IMAGE_BYTES=1_000_000,
)
class FacebookImageStoryTests(SimpleTestCase):
    def setUp(self):
        self.target = SimpleNamespace(
            id="target-1",
            content_type="STORY",
            social_account=SimpleNamespace(platform_account_id="page-test"),
            post=SimpleNamespace(caption="Not for photo uploads"),
        )
        self.media = SimpleNamespace(
            media_type="IMAGE",
            storage_provider=PostMediaStorageProvider.R2,
            mime_type="image/jpeg",
            file_size=80_000,
            media_access=SimpleNamespace(
                size=80_000, url="https://media.example/original.jpg"
            ),
        )
        for patcher in (
            patch.object(MetaPublisher, "_media", return_value=[self.media]),
            patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token",
                  return_value="test-token"),
            patch("apps.posts.publishing.meta.MetaAPIClient"),
        ):
            mock = patcher.start()
            self.addCleanup(patcher.stop)
        self.client = mock.return_value
        self.client.last_response_status_code = None
        self.client.post.return_value = {"id": "story-id"}
        self.client.upload_page_photo.return_value = {"id": "photo-id"}

    def publish(self):
        return MetaPublisher().publish_facebook(post_platform=self.target)

    def test_small_image_uses_original_url(self):
        self.media.media_access.size = 10_000
        self.media.file_size = 10_000
        self.client.post.side_effect = [{"id": "photo-id"}, {"id": "story-id"}]
        with patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize:
            self.publish()
        optimize.assert_not_called()
        self.client.upload_page_photo.assert_not_called()
        self.assertEqual(self.client.post.call_args_list[0].kwargs["data"], {
            "url": "https://media.example/original.jpg", "published": "false",
        })
        self.assertEqual(self.client.post.call_args_list[1].kwargs["data"], {
            "photo_id": "photo-id",
        })

    def test_small_cloudinary_image_keeps_url_path(self):
        self.media.storage_provider = PostMediaStorageProvider.CLOUDINARY
        self.media.media_access.size = 10_000
        self.client.post.side_effect = [{"id": "photo-id"}, {"id": "story-id"}]
        with patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize:
            self.publish()
        optimize.assert_not_called()
        self.client.upload_page_photo.assert_not_called()
        self.assertEqual(self.client.post.call_args_list[0].kwargs["data"]["url"],
                         "https://media.example/original.jpg")

    def test_small_r2_image_keeps_existing_url_behavior(self):
        self.media.media_access.size = 10_000
        self.media.mime_type = "image/webp"
        self.client.post.side_effect = [{"id": "photo-id"}, {"id": "story-id"}]
        with patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize:
            self.publish()
        optimize.assert_not_called()
        self.client.upload_page_photo.assert_not_called()

    def cloudinary_media(self):
        pixels = random.Random(7).randbytes(256 * 256 * 3)
        with Image.frombytes("RGB", (256, 256), pixels) as image:
            output = BytesIO()
            image.save(output, format="PNG")
        source = _CloudinaryFile(output.getvalue())
        self.media.storage_provider = PostMediaStorageProvider.CLOUDINARY
        self.media.mime_type = "image/png"
        self.media.file_size = source.size
        self.media.file = source
        del self.media.media_access
        return source

    def check_real_optimization(self, cloudinary=False, upload_failure=False):
        if cloudinary:
            source = self.cloudinary_media()
        else:
            source = self.cloudinary_media()
            self.media.storage_provider = PostMediaStorageProvider.R2
            self.media.r2_object_key = "test/original.png"
            self.media.media_access = SimpleNamespace(
                size=source.size, url="https://media.example/original.png"
            )
        observed = []

        def upload(page, **kwargs):
            self.assertEqual(page, "page-test")
            self.assertEqual(kwargs["access_token"], "test-token")
            self.assertIsNone(kwargs["caption"])
            self.assertIs(kwargs["published"], False)
            image_file = kwargs["image_file"]
            observed.append(Path(image_file.name))
            self.assertEqual(image_file.seek(0, 2), kwargs["file_size"])
            self.assertLessEqual(kwargs["file_size"], 50_000)
            image_file.seek(0)
            with Image.open(image_file) as image:
                self.assertEqual(image.format, "JPEG")
                image.load()
            if upload_failure:
                raise MetaAPIError("Upload failed.")
            return {"id": "photo-id"}

        self.client.upload_page_photo.side_effect = upload
        if not cloudinary:
            access_patch = patch(
                "apps.posts.media_access.R2MediaStorage"
            )
        with tempfile.TemporaryDirectory() as directory:
            if cloudinary:
                access_patch = patch(
                    "apps.posts.facebook_image_optimization._temporary_root",
                    return_value=Path(directory),
                )
            with access_patch as patched:
                if not cloudinary:
                    patched.return_value.open_file.return_value = SimpleNamespace(
                        stream=source.open("rb").file, close=source.close
                    )
                if upload_failure:
                    with self.assertRaises(MetaAPIError):
                        self.publish()
                else:
                    self.publish()
            self.assertTrue(observed)
            self.assertTrue(all(not path.exists() for path in observed))
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertTrue(source.file.closed)
        self.assertTrue(source.file.read_sizes)
        self.assertTrue(all(size == DOWNLOAD_CHUNK_BYTES for size in source.file.read_sizes))
        if upload_failure:
            self.client.post.assert_not_called()
        else:
            self.client.post.assert_called_once_with(
                "/page-test/photo_stories", access_token="test-token",
                data={"photo_id": "photo-id"},
            )

    def test_oversized_r2_stream_is_optimized_and_published(self):
        self.check_real_optimization()

    def test_oversized_cloudinary_stream_is_optimized_and_published(self):
        self.check_real_optimization(cloudinary=True)

    def test_temporary_derivative_removed_after_upload_failure(self):
        self.check_real_optimization(cloudinary=True, upload_failure=True)

    def test_optimization_failure_does_not_upload_original(self):
        with patch("apps.posts.publishing.meta.optimized_facebook_image",
                   side_effect=FacebookImageOptimizationError("Invalid image")):
            with self.assertRaises(FacebookImageOptimizationError):
                self.publish()
        self.client.post.assert_not_called()
        self.client.upload_page_photo.assert_not_called()

    def test_missing_photo_id_prevents_story(self):
        derivative = SimpleNamespace(file=BytesIO(b"jpeg"), size=4)
        self.client.upload_page_photo.return_value = {"id": " "}
        with patch("apps.posts.publishing.meta.optimized_facebook_image",
                   return_value=nullcontext(derivative)):
            with self.assertRaises(ProviderPublishingError):
                self.publish()
        self.client.post.assert_not_called()

    def test_url_upload_missing_id_prevents_story(self):
        self.media.media_access.size = 10_000
        self.client.post.return_value = {}
        with self.assertRaises(ProviderPublishingError):
            self.publish()
        self.assertEqual(self.client.post.call_count, 1)


class InstagramCarouselStoryChangeRegressionTests(SimpleTestCase):
    @patch("apps.posts.publishing.meta.get_active_instagram_credential")
    @patch("apps.posts.publishing.meta.decrypt_instagram_token", return_value="test-token")
    @patch("apps.posts.publishing.meta.InstagramAPIClient")
    def test_carousel_uses_original_images(self, client_class, decrypt, credential):
        credential.return_value = SimpleNamespace(encrypted_access_token="encrypted")
        client = client_class.return_value
        client.graph_post.side_effect = [{"id": "child-1"}, {"id": "child-2"}]
        target = SimpleNamespace(
            content_type="POST",
            social_account=SimpleNamespace(platform_account_id="ig-test"),
            post=SimpleNamespace(caption="caption"),
            provider_state={},
            save=Mock(),
        )
        media = [
            SimpleNamespace(
                media_type="IMAGE",
                storage_provider=PostMediaStorageProvider.R2,
                mime_type="image/jpeg",
                media_access=SimpleNamespace(url=f"https://media.example/{index}.jpg"),
            )
            for index in (1, 2)
        ]
        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize,
        ):
            with self.assertRaises(MediaProcessingPending):
                MetaPublisher().publish_instagram(post_platform=target)
        optimize.assert_not_called()
        self.assertEqual(target.provider_state["carousel_children"], ["child-1", "child-2"])
        self.assertEqual(
            [call.kwargs["data"]["image_url"] for call in client.graph_post.call_args_list],
            ["https://media.example/1.jpg", "https://media.example/2.jpg"],
        )
