"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import path, include
from django.http import HttpResponse

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", lambda request: HttpResponse("ok")),
    path("api/media/", include("apps.common.media_urls")),
    path("api/auth/", include("apps.accounts.urls")),
    path("api/organizations/", include("apps.organizations.urls")),
    path("api/plans/", include("apps.plans.urls")),
    path("api/content-planner/", include("apps.content_planner.urls")),
    path("api/integrations/meta/", include("apps.integrations.meta.urls")),
    path("api/integrations/instagram/", include("apps.integrations.instagram.urls")),
    path("api/posts/", include("apps.posts.urls")),
    path("api/dashboard/", include("apps.dashboard.urls")),
    path("api/notifications/", include("apps.notifications.urls")),
    path("api/insights/", include("apps.insights.urls")),
    path("api/reports/", include("apps.reports.urls")),
    path("api/ai/", include("apps.ai.urls")),
    path("api/", include("apps.social_accounts.urls")),
]
