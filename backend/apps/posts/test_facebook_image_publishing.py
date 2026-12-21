import json
from contextlib import nullcontext
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase
from django.utils import timezone

from apps.posts.models import PostMediaStorageProvider
from apps.posts.publishing.exceptions import ProviderPublishingError
from apps.posts.publishing.meta import MetaPublisher
from apps.integrations.meta.exceptions import MetaAPIError


class FacebookImagePublishingOptimizationTests(SimpleTestCase):
    def make_target(self, media):
        target = SimpleNamespace(
            social_account=SimpleNamespace(platform_account_id="page-test"),
            post=SimpleNamespace(caption="Test caption", media=None),
            content_type="POST",
            provider_state={"unrelated": "preserved"},
            save=Mock(),
        )
        target.media = media
        return target

    def make_media(
        self,
        *,
        provider,
        size,
        mime_type="image/jpeg",
        media_id="media-1",
        sort_order=0,
    ):
        return SimpleNamespace(
            id=media_id,
            pk=media_id,
            sort_order=sort_order,
            media_type="IMAGE",
            storage_provider=provider,
            mime_type=mime_type,
            media_access=SimpleNamespace(
                provider=provider,
                size=size,
                url="https://media.example/original.jpg",
            ),
        )

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_small_supported_r2_image_keeps_public_url_flow(
        self,
        client_class,
        get_token,
    ):
        media = self.make_media(
            provider=PostMediaStorageProvider.R2,
            size=8_500_000,
        )
        target = self.make_target(media)
        get_token.return_value = "test-token"
        client_class.return_value.post.return_value = {"id": "published-photo"}

        with (
            patch.object(MetaPublisher, "_media", return_value=[media]),
            patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize,
        ):
            result = MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(result["external_post_id"], "published-photo")
        client_class.return_value.post.assert_called_once_with(
            "/page-test/photos",
            access_token="test-token",
            data={"url": "https://media.example/original.jpg", "caption": "Test caption"},
        )
        client_class.return_value.upload_page_photo.assert_not_called()
        optimize.assert_not_called()

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_oversized_r2_image_uses_optimized_multipart_upload(
        self,
        client_class,
        get_token,
    ):
        media = self.make_media(
            provider=PostMediaStorageProvider.R2,
            size=20_000_000,
        )
        target = self.make_target(media)
        get_token.return_value = "test-token"
        client_class.return_value.upload_page_photo.return_value = {
            "id": "published-photo"
        }
        optimized_image = SimpleNamespace(file=BytesIO(b"jpeg"), size=4)

        with (
            patch.object(MetaPublisher, "_media", return_value=[media]),
            patch(
                "apps.posts.publishing.meta.optimized_facebook_image",
                return_value=nullcontext(optimized_image),
            ) as optimize,
        ):
            result = MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(result["external_post_id"], "published-photo")
        optimize.assert_called_once_with(media)
        client_class.return_value.upload_page_photo.assert_called_once_with(
            "page-test",
            access_token="test-token",
            caption="Test caption",
            image_file=optimized_image.file,
            file_size=4,
        )
        client_class.return_value.post.assert_not_called()

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_cloudinary_image_keeps_existing_url_publishing_behavior(
        self,
        client_class,
        get_token,
    ):
        media = self.make_media(
            provider=PostMediaStorageProvider.CLOUDINARY,
            size=20_000_000,
        )
        target = self.make_target(media)
        get_token.return_value = "test-token"
        client_class.return_value.post.return_value = {"id": "published-photo"}

        with (
            patch.object(MetaPublisher, "_media", return_value=[media]),
            patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize,
        ):
            MetaPublisher().publish_facebook(post_platform=target)

        client_class.return_value.post.assert_called_once_with(
            "/page-test/photos",
            access_token="test-token",
            data={"url": "https://media.example/original.jpg", "caption": "Test caption"},
        )
        client_class.return_value.upload_page_photo.assert_not_called()
        optimize.assert_not_called()

    def test_instagram_r2_helper_keeps_the_original_media_url(self):
        media = self.make_media(
            provider=PostMediaStorageProvider.R2,
            size=20_000_000,
        )
        self.assertEqual(
            MetaPublisher._instagram_media_url(media),
            "https://media.example/original.jpg",
        )


class FacebookCarouselImagePublishingTests(SimpleTestCase):
    def make_target(self, media):
        target = SimpleNamespace(
            social_account=SimpleNamespace(platform_account_id="page-test"),
            post=SimpleNamespace(caption="Test caption", media=None),
            content_type="POST",
            provider_state={"unrelated": "preserved"},
            save=Mock(),
        )
        target.media = media
        return target

    def make_media(
        self,
        *,
        provider,
        size,
        mime_type="image/jpeg",
        media_id="media-1",
        sort_order=0,
    ):
        return SimpleNamespace(
            id=media_id,
            pk=media_id,
            sort_order=sort_order,
            media_type="IMAGE",
            storage_provider=provider,
            mime_type=mime_type,
            media_access=SimpleNamespace(
                provider=provider,
                size=size,
                url=f"https://media.example/{media_id}.jpg",
            ),
        )

    def make_carousel(self, sizes, *, provider=PostMediaStorageProvider.R2):
        return [
            self.make_media(
                provider=provider,
                size=size,
                media_id=f"media-{index + 1}",
                sort_order=index,
            )
            for index, size in enumerate(sizes)
        ]

    def invoke(self, target, media, client_class, get_token):
        get_token.return_value = "test-token"
        with patch.object(MetaPublisher, "_media", return_value=media):
            return MetaPublisher().publish_facebook(post_platform=target)

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_two_oversized_r2_images_upload_derivatives_and_keep_order(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([20_966_546, 51_197_131])
        target = self.make_target(media)
        optimized = [
            SimpleNamespace(file=BytesIO(b"jpeg-one"), size=8_000_000),
            SimpleNamespace(file=BytesIO(b"jpeg-two"), size=8_500_000),
        ]
        client = client_class.return_value
        client.upload_page_photo.side_effect = [
            {"id": "photo-1"},
            {"id": "photo-2"},
        ]
        client.post.return_value = {"id": "feed-post"}

        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch(
                "apps.posts.publishing.meta.optimized_facebook_image",
                side_effect=[nullcontext(optimized[0]), nullcontext(optimized[1])],
            ) as optimize,
        ):
            result = MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(result["external_post_id"], "feed-post")
        self.assertEqual(optimize.call_args_list, [call(media[0]), call(media[1])])
        self.assertEqual(client.upload_page_photo.call_count, 2)
        for upload_call, derivative in zip(
            client.upload_page_photo.call_args_list,
            optimized,
        ):
            self.assertEqual(upload_call.kwargs["caption"], None)
            self.assertIs(upload_call.kwargs["published"], False)
            self.assertIs(upload_call.kwargs["image_file"], derivative.file)
            self.assertEqual(upload_call.kwargs["file_size"], derivative.size)
        feed_payload = client.post.call_args.kwargs["data"]
        self.assertEqual(
            json.loads(feed_payload["attached_media"]),
            [{"media_fbid": "photo-1"}, {"media_fbid": "photo-2"}],
        )
        self.assertEqual(target.provider_state["unrelated"], "preserved")
        carousel_state = target.provider_state["facebook_carousel"]
        self.assertEqual(
            [photo["photo_id"] for photo in carousel_state["photos"]],
            ["photo-1", "photo-2"],
        )
        self.assertEqual(carousel_state["feed_post_id"], "feed-post")

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_mixed_small_and_oversized_r2_only_optimizes_oversized_image(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 20_000_000])
        target = self.make_target(media)
        optimized = SimpleNamespace(file=BytesIO(b"optimized"), size=100)
        client = client_class.return_value
        client.post.side_effect = [{"id": "small-photo"}, {"id": "feed-post"}]
        client.upload_page_photo.return_value = {"id": "large-photo"}

        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch(
                "apps.posts.publishing.meta.optimized_facebook_image",
                return_value=nullcontext(optimized),
            ) as optimize,
        ):
            MetaPublisher().publish_facebook(post_platform=target)

        optimize.assert_called_once_with(media[1])
        client.post.assert_any_call(
            "/page-test/photos",
            access_token="test-token",
            data={"url": "https://media.example/media-1.jpg", "published": "false"},
        )
        client.upload_page_photo.assert_called_once()
        self.assertEqual(
            json.loads(client.post.call_args.kwargs["data"]["attached_media"]),
            [{"media_fbid": "small-photo"}, {"media_fbid": "large-photo"}],
        )

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_all_small_r2_carousel_images_keep_url_uploads(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 8_000_000])
        target = self.make_target(media)
        client_class.return_value.post.side_effect = [
            {"id": "photo-1"},
            {"id": "photo-2"},
            {"id": "feed-post"},
        ]

        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize,
        ):
            MetaPublisher().publish_facebook(post_platform=target)

        optimize.assert_not_called()
        client_class.return_value.upload_page_photo.assert_not_called()
        self.assertEqual(client_class.return_value.post.call_count, 3)

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_cloudinary_carousel_keeps_url_upload_path(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel(
            [20_000_000, 50_000_000],
            provider=PostMediaStorageProvider.CLOUDINARY,
        )
        target = self.make_target(media)
        client_class.return_value.post.side_effect = [
            {"id": "photo-1"},
            {"id": "photo-2"},
            {"id": "feed-post"},
        ]

        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch("apps.posts.publishing.meta.optimized_facebook_image") as optimize,
        ):
            MetaPublisher().publish_facebook(post_platform=target)

        optimize.assert_not_called()
        client_class.return_value.upload_page_photo.assert_not_called()

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_optimization_failure_stops_without_publishing_incomplete_carousel(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([20_000_000, 5_000_000])
        target = self.make_target(media)

        with (
            patch.object(MetaPublisher, "_media", return_value=media),
            patch(
                "apps.posts.publishing.meta.optimized_facebook_image",
                side_effect=ValueError("optimization failed"),
            ),
        ):
            with self.assertRaises(ValueError):
                MetaPublisher().publish_facebook(post_platform=target)

        client_class.return_value.upload_page_photo.assert_not_called()
        client_class.return_value.post.assert_not_called()
        self.assertIsNone(target.provider_state["facebook_carousel"]["in_flight"])

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_first_photo_failure_stops_before_feed_publish(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        client_class.return_value.post.side_effect = MetaAPIError(
            "Rejected",
            status_code=400,
            error_payload={"error": {"message": "Rejected", "code": 100}},
        )

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(MetaAPIError):
                MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(client_class.return_value.post.call_count, 1)
        self.assertIsNone(
            target.provider_state["facebook_carousel"]["photos"][0]["photo_id"]
        )
        self.assertIsNone(target.provider_state["facebook_carousel"]["in_flight"])

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_confirmed_photo_ids_are_reused_on_retry_after_second_failure(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        client = client_class.return_value
        definite_error = MetaAPIError(
            "Rejected",
            status_code=400,
            error_payload={"error": {"message": "Rejected", "code": 100}},
        )
        client.post.side_effect = [{"id": "first-photo"}, definite_error]

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(MetaAPIError):
                MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(
            target.provider_state["facebook_carousel"]["photos"][0]["photo_id"],
            "first-photo",
        )
        client.post.side_effect = [{"id": "second-photo"}, {"id": "feed-post"}]
        with patch.object(MetaPublisher, "_media", return_value=media):
            MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(client.post.call_count, 4)
        self.assertEqual(
            json.loads(client.post.call_args.kwargs["data"]["attached_media"]),
            [{"media_fbid": "first-photo"}, {"media_fbid": "second-photo"}],
        )

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_feed_failure_retry_reuses_all_uploaded_photo_ids(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        client = client_class.return_value
        feed_error = MetaAPIError(
            "Feed rejected",
            status_code=400,
            error_payload={"error": {"message": "Rejected", "code": 100}},
        )
        client.post.side_effect = [
            {"id": "photo-1"},
            {"id": "photo-2"},
            feed_error,
        ]

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(MetaAPIError):
                MetaPublisher().publish_facebook(post_platform=target)

        client.post.side_effect = [{"id": "feed-post"}]
        with patch.object(MetaPublisher, "_media", return_value=media):
            result = MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(result["external_post_id"], "feed-post")
        self.assertEqual(client.post.call_count, 4)

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_ambiguous_photo_failure_is_not_repeated(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        client = client_class.return_value
        client.post.side_effect = MetaAPIError("Transport outcome unknown")

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(ProviderPublishingError) as raised:
                MetaPublisher().publish_facebook(post_platform=target)
        self.assertTrue(raised.exception.ambiguous_media_publish)
        self.assertEqual(client.post.call_count, 1)

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(ProviderPublishingError) as resumed:
                MetaPublisher().publish_facebook(post_platform=target)
        self.assertTrue(resumed.exception.ambiguous_media_publish)
        self.assertEqual(client.post.call_count, 1)

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_ambiguous_feed_failure_is_not_repeated(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        client = client_class.return_value
        client.post.side_effect = [
            {"id": "photo-1"},
            {"id": "photo-2"},
            MetaAPIError("Feed transport outcome unknown"),
        ]

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(ProviderPublishingError) as raised:
                MetaPublisher().publish_facebook(post_platform=target)
        self.assertTrue(raised.exception.ambiguous_media_publish)
        self.assertEqual(client.post.call_count, 3)

        with patch.object(MetaPublisher, "_media", return_value=media):
            with self.assertRaises(ProviderPublishingError) as resumed:
                MetaPublisher().publish_facebook(post_platform=target)
        self.assertTrue(resumed.exception.ambiguous_media_publish)
        self.assertEqual(client.post.call_count, 3)

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_stale_media_order_state_is_not_reused(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        target.provider_state["facebook_carousel"] = {
            "media": [
                {"post_media_id": "media-2", "sort_order": 1},
                {"post_media_id": "media-1", "sort_order": 0},
            ],
            "photos": [
                {"post_media_id": "media-2", "sort_order": 1, "photo_id": "stale-2"},
                {"post_media_id": "media-1", "sort_order": 0, "photo_id": "stale-1"},
            ],
        }
        client_class.return_value.post.side_effect = [
            {"id": "new-1"},
            {"id": "new-2"},
            {"id": "feed-post"},
        ]

        with patch.object(MetaPublisher, "_media", return_value=media):
            MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(
            json.loads(client_class.return_value.post.call_args.kwargs["data"]["attached_media"]),
            [{"media_fbid": "new-1"}, {"media_fbid": "new-2"}],
        )

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_saved_feed_result_prevents_duplicate_post_on_retry(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        target.provider_state["facebook_carousel"] = {
            "media": [
                {"post_media_id": "media-1", "sort_order": 0},
                {"post_media_id": "media-2", "sort_order": 1},
            ],
            "photos": [
                {"post_media_id": "media-1", "sort_order": 0, "photo_id": "photo-1"},
                {"post_media_id": "media-2", "sort_order": 1, "photo_id": "photo-2"},
            ],
            "in_flight": None,
            "feed_post_id": "already-published-feed",
        }

        with patch.object(MetaPublisher, "_media", return_value=media):
            result = MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(result["external_post_id"], "already-published-feed")
        client_class.return_value.post.assert_not_called()
        client_class.return_value.upload_page_photo.assert_not_called()

    @patch("apps.posts.publishing.meta.MetaCredentialService.get_access_token")
    @patch("apps.posts.publishing.meta.MetaAPIClient")
    def test_expired_unpublished_photo_ids_are_uploaded_again(
        self,
        client_class,
        get_token,
    ):
        get_token.return_value = "test-token"
        media = self.make_carousel([5_000_000, 6_000_000])
        target = self.make_target(media)
        expired_at = (timezone.now() - timedelta(hours=24)).isoformat()
        target.provider_state["facebook_carousel"] = {
            "media": [
                {"post_media_id": "media-1", "sort_order": 0},
                {"post_media_id": "media-2", "sort_order": 1},
            ],
            "photos": [
                {
                    "post_media_id": "media-1",
                    "sort_order": 0,
                    "photo_id": "expired-1",
                    "confirmed_at": expired_at,
                },
                {
                    "post_media_id": "media-2",
                    "sort_order": 1,
                    "photo_id": "expired-2",
                    "confirmed_at": expired_at,
                },
            ],
            "in_flight": None,
            "feed_post_id": None,
        }
        client_class.return_value.post.side_effect = [
            {"id": "new-1"},
            {"id": "new-2"},
            {"id": "feed-post"},
        ]

        with patch.object(MetaPublisher, "_media", return_value=media):
            MetaPublisher().publish_facebook(post_platform=target)

        self.assertEqual(
            json.loads(client_class.return_value.post.call_args.kwargs["data"]["attached_media"]),
            [{"media_fbid": "new-1"}, {"media_fbid": "new-2"}],
        )
