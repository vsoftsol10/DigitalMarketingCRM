from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.common.models import R2UploadSession
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount, SocialPlatform

from .media_access import PostMediaAccess
from .models import (
    MediaUploadSession,
    MediaUploadStatus,
    Post,
    PostMedia,
    PostMediaStorageProvider,
    PostMediaType,
    PostPublishType,
    PostStatus,
)
from .services import MediaUploadValidationError, create_post


class PostMediaProviderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="r2-post-media@example.com", first_name="Owner", password="pw"
        )
        self.other_user = User.objects.create_user(
            email="r2-post-media-other@example.com", first_name="Other", password="pw"
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-R2-POST-MEDIA",
            name="R2 Post Media",
            slug="r2-post-media",
            industry="Retail",
            created_by=self.user,
        )
        self.other_organization = Organization.objects.create(
            organization_id="ORG-R2-POST-OTHER",
            name="Other R2 Org",
            slug="r2-post-other",
            industry="Retail",
            created_by=self.user,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.FACEBOOK,
            platform_account_id="r2-post-media-page",
            account_name="R2 Page",
        )

    def make_r2_session(self, **overrides):
        fields = {
            "user": self.user,
            "organization": self.organization,
            "object_key": f"organizations/{self.organization.pk}/media/{User.objects.count()}.jpg",
            "original_filename": "photo.jpg",
            "content_type": "image/jpeg",
            "media_type": "IMAGE",
            "expected_size": 1024,
            "actual_size": 1024,
            "metadata": {"width": 100, "height": 100, "format": "JPEG"},
            "status": R2UploadSession.Status.COMPLETED,
            "expires_at": timezone.now() + timedelta(hours=1),
        }
        fields.update(overrides)
        return R2UploadSession.objects.create(**fields)

    def create_post_with_media(self, *, session_ids, organization=None, user=None):
        return create_post(
            organization=organization or self.organization,
            created_by=user or self.user,
            validated_data={
                "targets": [
                    {
                        "social_account": self.account.id,
                        "content_type": "POST",
                    }
                ],
                "r2_upload_session_ids": [str(value) for value in session_ids],
                "caption": "R2 media post",
                "publish_type": PostPublishType.DRAFT,
                "timezone": "UTC",
            },
        )

    def test_r2_session_attaches_as_r2_reference_without_cloudinary_file_name(self):
        session = self.make_r2_session()

        post = self.create_post_with_media(session_ids=[session.id])

        media = post.media.get()
        self.assertEqual(media.storage_provider, PostMediaStorageProvider.R2)
        self.assertEqual(media.r2_upload_session_id, session.id)
        self.assertEqual(media.r2_object_key, session.object_key)
        self.assertEqual(media.file.name, "")
        self.assertEqual(media.file_size, session.actual_size)
        self.assertEqual(media.mime_type, "image/jpeg")

    def test_r2_video_session_attaches_with_verified_probe_metadata(self):
        session = self.make_r2_session(
            object_key=f"organizations/{self.organization.pk}/media/{User.objects.count()}.mp4",
            original_filename="clip.mp4",
            content_type="video/mp4",
            media_type="VIDEO",
            expected_size=4096,
            actual_size=4096,
            metadata={
                "content_type": "video/mp4",
                "duration": 8.25,
                "width": 1080,
                "height": 1920,
                "frame_rate": 29.97,
            },
        )

        post = self.create_post_with_media(session_ids=[session.id])

        media = post.media.get()
        self.assertEqual(media.storage_provider, PostMediaStorageProvider.R2)
        self.assertEqual(media.media_type, PostMediaType.VIDEO)
        self.assertEqual(media.r2_object_key, session.object_key)
        self.assertEqual(media.file.name, "")

    def test_r2_session_cannot_be_reused_or_duplicated(self):
        session = self.make_r2_session()
        self.create_post_with_media(session_ids=[session.id])

        with self.assertRaises(MediaUploadValidationError):
            self.create_post_with_media(session_ids=[session.id])
        with self.assertRaises(MediaUploadValidationError):
            self.create_post_with_media(session_ids=[session.id, session.id])

    def test_r2_session_requires_matching_user_organization_completed_status_and_expiry(self):
        foreign_user_session = self.make_r2_session(
            user=self.other_user,
            object_key="organizations/foreign/media/user.jpg",
        )
        foreign_org_session = self.make_r2_session(
            organization=self.other_organization,
            object_key="organizations/foreign/media/org.jpg",
        )
        unverified_session = self.make_r2_session(
            status=R2UploadSession.Status.PENDING,
            object_key="organizations/unverified/media/photo.jpg",
        )
        expired_session = self.make_r2_session(
            expires_at=timezone.now() - timedelta(seconds=1),
            object_key="organizations/expired/media/photo.jpg",
        )

        for session in (
            foreign_user_session,
            foreign_org_session,
            unverified_session,
            expired_session,
        ):
            with self.subTest(session=session.id):
                with self.assertRaises(MediaUploadValidationError):
                    self.create_post_with_media(session_ids=[session.id])

    def test_existing_cloudinary_post_media_defaults_to_cloudinary_reference(self):
        post = Post.objects.create(
            organization=self.organization,
            created_by=self.user,
            publish_type=PostPublishType.DRAFT,
            status=PostStatus.DRAFT,
        )
        media = PostMedia.objects.create(
            post=post,
            media_type=PostMediaType.IMAGE,
            file="__image__/post-media/legacy-asset::v123",
            original_filename="legacy.jpg",
            mime_type="image/jpeg",
        )

        self.assertEqual(media.storage_provider, PostMediaStorageProvider.CLOUDINARY)
        self.assertIsNone(media.r2_upload_session_id)
        self.assertEqual(media.r2_object_key, "")
        self.assertEqual(media.file.name, "__image__/post-media/legacy-asset::v123")

    def test_cloudinary_upload_session_attachment_keeps_existing_file_reference(self):
        session = MediaUploadSession.objects.create(
            organization=self.organization,
            created_by=self.user,
            original_filename="legacy.jpg",
            content_type="image/jpeg",
            media_type=PostMediaType.IMAGE,
            expected_size=1024,
            cloudinary_public_id="post-media/legacy-asset",
            cloudinary_asset_id="legacy-asset-id",
            cloudinary_version=123,
            status=MediaUploadStatus.READY,
            metadata={"width": 100, "height": 100, "format": "jpg"},
            expires_at=timezone.now() + timedelta(hours=1),
        )

        post = create_post(
            organization=self.organization,
            created_by=self.user,
            validated_data={
                "targets": [{"social_account": self.account.id, "content_type": "POST"}],
                "media_asset_ids": [str(session.id)],
                "caption": "Cloudinary remains supported",
                "publish_type": PostPublishType.DRAFT,
                "timezone": "UTC",
            },
        )

        media = post.media.get()
        self.assertEqual(media.storage_provider, PostMediaStorageProvider.CLOUDINARY)
        self.assertIsNone(media.r2_upload_session_id)
        self.assertEqual(media.r2_object_key, "")
        self.assertEqual(media.file.name, session.storage_name)
        session.refresh_from_db()
        self.assertEqual(session.attached_post_id, post.id)

    @patch("apps.posts.media_access.R2MediaStorage")
    def test_provider_neutral_access_returns_r2_public_url_and_stream(self, storage_class):
        session = self.make_r2_session()
        media = SimpleNamespace(
            storage_provider=PostMediaStorageProvider.R2,
            r2_upload_session=session,
            r2_object_key=session.object_key,
            file_size=1024,
            file=None,
        )
        body = Mock()
        storage = storage_class.return_value
        storage.public_url.return_value = "https://media.example/object.jpg"
        storage.open_file.return_value = SimpleNamespace(stream=body, close=Mock())
        access = PostMediaAccess(media)

        self.assertEqual(access.url, "https://media.example/object.jpg")
        self.assertIs(access.open(), body)
        self.assertEqual(access.size, 1024)
        access.close()
        storage.open_file.return_value.close.assert_called_once_with()

    def test_provider_neutral_access_preserves_cloudinary_url_and_open_behavior(self):
        stream = Mock()
        cloudinary_file = Mock()
        cloudinary_file.url = "https://res.cloudinary.com/example/image/upload/legacy.jpg"
        cloudinary_file.file = stream
        media = SimpleNamespace(
            storage_provider=PostMediaStorageProvider.CLOUDINARY,
            file=cloudinary_file,
            file_size=16,
        )
        access = PostMediaAccess(media)

        self.assertEqual(access.url, cloudinary_file.url)
        self.assertIs(access.open(), stream)
        cloudinary_file.open.assert_called_once_with("rb")
        access.close()
        cloudinary_file.close.assert_called_once_with()

    def test_post_media_provider_constraint_requires_matching_r2_reference(self):
        post = Post.objects.create(
            organization=self.organization,
            created_by=self.user,
            publish_type=PostPublishType.DRAFT,
            status=PostStatus.DRAFT,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PostMedia.objects.create(
                    post=post,
                    media_type=PostMediaType.IMAGE,
                    storage_provider=PostMediaStorageProvider.R2,
                    file="",
                )


class R2PostMediaAPITests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="r2-post-api@example.com", first_name="Owner", password="pw"
        )
        self.organization = Organization.objects.create(
            organization_id="ORG-R2-POST-API",
            name="R2 API",
            slug="r2-post-api",
            industry="Retail",
            created_by=self.user,
        )
        self.account = SocialAccount.objects.create(
            organization=self.organization,
            platform=SocialPlatform.FACEBOOK,
            platform_account_id="r2-post-api-page",
            account_name="R2 API Page",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.url = f"/api/posts/organizations/{self.organization.organization_id}/"

    @patch("apps.posts.media_access.R2MediaStorage")
    def test_create_post_api_attaches_completed_r2_session_and_returns_url(self, storage_class):
        session = R2UploadSession.objects.create(
            user=self.user,
            organization=self.organization,
            object_key=f"organizations/{self.organization.pk}/media/api-image.jpg",
            original_filename="api-image.jpg",
            content_type="image/jpeg",
            media_type="IMAGE",
            expected_size=321,
            actual_size=321,
            metadata={"width": 100, "height": 100, "format": "JPEG"},
            status=R2UploadSession.Status.COMPLETED,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        storage_class.return_value.public_url.return_value = "https://media.example/api-image.jpg"

        response = self.client.post(
            self.url,
            {
                "targets": [
                    {
                        "social_account": str(self.account.id),
                        "content_type": "POST",
                    }
                ],
                "r2_upload_session_ids": [str(session.id)],
                "caption": "R2-backed post",
                "publish_type": "DRAFT",
                "timezone": "UTC",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        media_data = response.data["data"]["media"][0]
        self.assertEqual(media_data["file_url"], "https://media.example/api-image.jpg")
        self.assertEqual(media_data["file_size"], 321)
        media = PostMedia.objects.get(r2_upload_session=session)
        self.assertEqual(media.storage_provider, PostMediaStorageProvider.R2)

    def test_create_post_api_rejects_mixed_providers_and_invalid_r2_session_id(self):
        mixed = self.client.post(
            self.url,
            {
                "targets": [
                    {
                        "social_account": str(self.account.id),
                        "content_type": "POST",
                    }
                ],
                "media_asset_ids": ["00000000-0000-0000-0000-000000000001"],
                "r2_upload_session_ids": ["00000000-0000-0000-0000-000000000002"],
                "publish_type": "DRAFT",
            },
            format="json",
        )
        self.assertEqual(mixed.status_code, 400)

        invalid_id = self.client.post(
            self.url,
            {
                "targets": [
                    {
                        "social_account": str(self.account.id),
                        "content_type": "POST",
                    }
                ],
                "r2_upload_session_ids": ["not-a-uuid"],
                "publish_type": "DRAFT",
            },
            format="json",
        )
        self.assertEqual(invalid_id.status_code, 400)
