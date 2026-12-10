from django.urls import path

from .views import AICaptionChatAPIView, AICaptionGenerateAPIView


urlpatterns = [
    path(
        "captions/chat/",
        AICaptionChatAPIView.as_view(),
        name="ai-caption-chat",
    ),
    path(
        "captions/generate/",
        AICaptionGenerateAPIView.as_view(),
        name="ai-caption-generate",
    ),
]
