from django.urls import path

from apps.common.media_upload_views import (
    R2UploadSessionCompleteAPIView,
    R2UploadSessionCreateAPIView,
    R2UploadSessionStatusAPIView,
)

urlpatterns = [
    path(
        "organizations/<str:organization_id>/upload-sessions/",
        R2UploadSessionCreateAPIView.as_view(),
        name="r2-upload-session-create",
    ),
    path(
        "organizations/<str:organization_id>/upload-sessions/complete/",
        R2UploadSessionCompleteAPIView.as_view(),
        name="r2-upload-session-complete",
    ),
    path(
        "organizations/<str:organization_id>/upload-sessions/<uuid:upload_id>/status/",
        R2UploadSessionStatusAPIView.as_view(),
        name="r2-upload-session-status",
    ),
]
