from django.urls import path

from apps.accounts.views import (
    ChangePasswordAPIView,
    LoginAPIView,
    LogoutAPIView,
    MeAPIView,
    RateLimitedTokenRefreshView,
)
from apps.accounts.profile_image_upload_views import (
    ProfileImageUploadSessionCompleteAPIView,
    ProfileImageUploadSessionCreateAPIView,
)

urlpatterns = [
    # Authentication
    path(
        "login/",
        LoginAPIView.as_view(),
        name="login",
    ),
    path(
        "refresh/",
        RateLimitedTokenRefreshView.as_view(),
        name="token-refresh",
    ),
    path(
        "logout/",
        LogoutAPIView.as_view(),
        name="logout",
    ),
    # Current user
    path(
        "me/",
        MeAPIView.as_view(),
        name="me",
    ),
    path(
        "me/profile-image-upload-sessions/",
        ProfileImageUploadSessionCreateAPIView.as_view(),
        name="profile-image-upload-session-create",
    ),
    path(
        "me/profile-image-upload-sessions/<uuid:upload_id>/complete/",
        ProfileImageUploadSessionCompleteAPIView.as_view(),
        name="profile-image-upload-session-complete",
    ),
    # Password
    path(
        "change-password/",
        ChangePasswordAPIView.as_view(),
        name="change-password",
    ),
]
