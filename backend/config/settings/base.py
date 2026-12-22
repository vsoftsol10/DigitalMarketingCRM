from pathlib import Path
from decouple import AutoConfig
from datetime import timedelta
import dj_database_url
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent.parent
config = AutoConfig(search_path=BASE_DIR)

SECRET_KEY = config("SECRET_KEY")

DEBUG = config("DEBUG", cast=bool)

ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="127.0.0.1,localhost").split(",")

INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT = config(
    "INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT",
    default=10,
    cast=int,
)
if INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT < 1:
    raise ImproperlyConfigured(
        "INSIGHTS_MAX_MEDIA_PAGES_PER_ATTEMPT must be a positive integer."
    )

INSTALLED_APPS = [
    # Django Apps
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third Party
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "cloudinary",
    "cloudinary_storage",
    "django_extensions",
    # Local Apps
    "apps.common",
    "apps.activities",
    "apps.accounts",
    "apps.organizations",
    "apps.brand_assets",
    "apps.social_accounts",
    "apps.content_planner",
    "apps.posts",
    "apps.scheduler",
    "apps.insights",
    "apps.reports",
    "apps.ai",
    "apps.notifications",
    "apps.plans",
    "apps.dashboard",
    # "apps.integrations.meta",
    "apps.integrations.meta.apps.MetaIntegrationConfig",
    "apps.integrations.instagram.apps.InstagramIntegrationConfig",
]

CLOUDINARY_STORAGE = {
    "CLOUD_NAME": config("CLOUDINARY_CLOUD_NAME"),
    "API_KEY": config("CLOUDINARY_API_KEY"),
    "API_SECRET": config("CLOUDINARY_API_SECRET"),
}

# R2 is configured for the Phase 1 storage foundation only. These values remain
# optional at Django startup so existing Cloudinary deployments continue to
# load unchanged. The R2 adapter validates them when an R2 operation is used.
R2_ACCOUNT_ID = config("R2_ACCOUNT_ID", default="").strip()
R2_ACCESS_KEY_ID = config("R2_ACCESS_KEY_ID", default="").strip()
R2_SECRET_ACCESS_KEY = config("R2_SECRET_ACCESS_KEY", default="").strip()
R2_BUCKET_NAME = config("R2_BUCKET_NAME", default="").strip()
R2_ENDPOINT_URL = config("R2_ENDPOINT_URL", default="").strip()
R2_REGION = config("R2_REGION", default="auto").strip()
R2_PUBLIC_URL = config("R2_PUBLIC_URL", default="").strip()
R2_PROFILE_STAGING_BUCKET_NAME = config("R2_PROFILE_STAGING_BUCKET_NAME", default="").strip()
R2_PROFILE_STAGING_ACCESS_KEY_ID = config("R2_PROFILE_STAGING_ACCESS_KEY_ID", default="").strip()
R2_PROFILE_STAGING_SECRET_ACCESS_KEY = config(
    "R2_PROFILE_STAGING_SECRET_ACCESS_KEY", default=""
).strip()
PROFILE_IMAGE_PROCESSING_LEASE_SECONDS = config(
    "PROFILE_IMAGE_PROCESSING_LEASE_SECONDS", default=300, cast=int
)
if PROFILE_IMAGE_PROCESSING_LEASE_SECONDS < 1:
    raise ImproperlyConfigured("PROFILE_IMAGE_PROCESSING_LEASE_SECONDS must be positive.")
R2_UPLOAD_URL_TTL_SECONDS = config(
    "R2_UPLOAD_URL_TTL_SECONDS",
    default=600,
    cast=int,
)
R2_UPLOAD_SESSION_TTL_SECONDS = config(
    "R2_UPLOAD_SESSION_TTL_SECONDS",
    default=3600,
    cast=int,
)
if not 1 <= R2_UPLOAD_URL_TTL_SECONDS <= 604800:
    raise ImproperlyConfigured(
        "R2_UPLOAD_URL_TTL_SECONDS must be between 1 and 604800."
    )
if R2_UPLOAD_SESSION_TTL_SECONDS < R2_UPLOAD_URL_TTL_SECONDS:
    raise ImproperlyConfigured(
        "R2_UPLOAD_SESSION_TTL_SECONDS must be at least R2_UPLOAD_URL_TTL_SECONDS."
    )

# Direct post-media uploads are signed by the API and sent from the browser
# straight to Cloudinary. Keep these limits configurable per deployment/plan;
# they are policy ceilings, not a promise that every destination accepts every
# asset.
MEDIA_UPLOAD_MAX_IMAGE_BYTES = config(
    "MEDIA_UPLOAD_MAX_IMAGE_BYTES",
    default=100_000_000,
    cast=int,
)
MEDIA_UPLOAD_MAX_VIDEO_BYTES = config(
    "MEDIA_UPLOAD_MAX_VIDEO_BYTES",
    default=1_073_741_824,
    cast=int,
)

# Facebook Page Photos documents a 10 MB limit. Keep a configurable safety
# margin so generated JPEG derivatives remain comfortably below that boundary.
FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES = config(
    "FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES",
    default=9_000_000,
    cast=int,
)
if not 1 <= FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES <= 9_000_000:
    raise ImproperlyConfigured(
        "FACEBOOK_IMAGE_OPTIMIZATION_MAX_BYTES must be between 1 and 9000000."
    )
FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS = config(
    "FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS",
    default=40_000_000,
    cast=int,
)
if not 1 <= FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS <= 40_000_000:
    raise ImproperlyConfigured(
        "FACEBOOK_IMAGE_OPTIMIZATION_MAX_PIXELS must be between 1 and 40000000."
    )
FACEBOOK_IMAGE_UPLOAD_CONNECT_TIMEOUT_SECONDS = config(
    "FACEBOOK_IMAGE_UPLOAD_CONNECT_TIMEOUT_SECONDS",
    default=10,
    cast=int,
)
FACEBOOK_IMAGE_UPLOAD_READ_TIMEOUT_SECONDS = config(
    "FACEBOOK_IMAGE_UPLOAD_READ_TIMEOUT_SECONDS",
    default=120,
    cast=int,
)
if FACEBOOK_IMAGE_UPLOAD_CONNECT_TIMEOUT_SECONDS < 1:
    raise ImproperlyConfigured(
        "FACEBOOK_IMAGE_UPLOAD_CONNECT_TIMEOUT_SECONDS must be positive."
    )
if FACEBOOK_IMAGE_UPLOAD_READ_TIMEOUT_SECONDS < 1:
    raise ImproperlyConfigured(
        "FACEBOOK_IMAGE_UPLOAD_READ_TIMEOUT_SECONDS must be positive."
    )

MEDIA_UPLOAD_SESSION_TTL_SECONDS = config(
    "MEDIA_UPLOAD_SESSION_TTL_SECONDS",
    default=6 * 60 * 60,
    cast=int,
)
MEDIA_UPLOAD_CHUNK_SIZE_BYTES = config(
    "MEDIA_UPLOAD_CHUNK_SIZE_BYTES",
    default=20 * 1024 * 1024,
    cast=int,
)
MEDIA_UPLOAD_CHUNK_THRESHOLD_BYTES = config(
    "MEDIA_UPLOAD_CHUNK_THRESHOLD_BYTES",
    default=20 * 1024 * 1024,
    cast=int,
)
MEDIA_UPLOAD_ALLOWED_IMAGE_TYPES = tuple(
    item.strip()
    for item in config(
        "MEDIA_UPLOAD_ALLOWED_IMAGE_TYPES",
        default="image/jpeg,image/png,image/webp",
    ).split(",")
    if item.strip()
)
MEDIA_UPLOAD_ALLOWED_VIDEO_TYPES = tuple(
    item.strip()
    for item in config(
        "MEDIA_UPLOAD_ALLOWED_VIDEO_TYPES",
        default="video/mp4,video/quicktime",
    ).split(",")
    if item.strip()
)

STORAGES = {
    "default": {
        "BACKEND": "cloudinary_storage.storage.MediaCloudinaryStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "apps.insights.performance.InsightsReadPerformanceMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# DATABASES = {
#     "default": {
#         "ENGINE": "django.db.backends.postgresql",
#         "NAME": config("DB_NAME"),
#         "USER": config("DB_USER"),
#         "PASSWORD": config("DB_PASSWORD"),
#         "HOST": config("DB_HOST"),
#         "PORT": config("DB_PORT", cast=int),
#     }
# }

DATABASES = {"default": dj_database_url.config(default=config("DATABASE_URL"))}

# Request-scoped timings for the Insights snapshot read endpoints. Disabled by default.
INSIGHTS_PERFORMANCE_LOGGING = config(
    "INSIGHTS_PERFORMANCE_LOGGING",
    default=False,
    cast=bool,
)
INSIGHTS_SYNC_PERFORMANCE_LOGGING = config(
    "INSIGHTS_SYNC_PERFORMANCE_LOGGING",
    default=False,
    cast=bool,
)

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

LANGUAGE_CODE = "en-us"

TIME_ZONE = "Asia/Kolkata"

USE_I18N = True

USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# MEDIA_URL = "/media/"
# MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.User"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.StandardResultsSetPagination",
    "PAGE_SIZE": 10,
    "EXCEPTION_HANDLER": "apps.common.exception_handler.custom_exception_handler",
}

# Endpoint-specific Redis rate limits. These scopes are configuration only;
# views opt in explicitly by declaring RedisRateThrottle subclasses.
DMC_RATE_LIMITS = {
    "login": ((5, 60), (30, 3600)),
    "token_refresh": ((10, 60), (30, 3600)),
    "media_upload_create": ((20, 60),),
    "media_upload_finalize": ((30, 60),),
    "media_upload_finalize_session": ((5, 60),),
    "profile_image_upload_create": ((
        config("PROFILE_IMAGE_UPLOAD_CREATE_PER_MINUTE", default=10, cast=int), 60
    ),),
    "profile_image_upload_complete": ((
        config("PROFILE_IMAGE_UPLOAD_COMPLETE_PER_MINUTE", default=15, cast=int), 60
    ),),
    "ai_caption_generate": ((5, 60), (100, 86400)),
    "publish_now": ((5, 60),),
    "publish_target_now": ((5, 60),),
    "publish_retry": ((3, 60), (20, 3600)),
}
DMC_RATE_LIMIT_REDIS_FAILURE_POLICY = config(
    "DMC_RATE_LIMIT_REDIS_FAILURE_POLICY",
    default="closed",
).strip().lower()
if DMC_RATE_LIMIT_REDIS_FAILURE_POLICY not in {"closed", "open"}:
    raise ImproperlyConfigured(
        "DMC_RATE_LIMIT_REDIS_FAILURE_POLICY must be 'closed' or 'open'."
    )

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

# CORS_ALLOWED_ORIGINS = [
#     "http://localhost:5173",
# ]

CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "https://digitalmarketing.thevsoft.com",
]

CORS_ALLOW_HEADERS = [
    *default_headers,
    "idempotency-key",
]
CORS_EXPOSE_HEADERS = ["Retry-After"]

CSRF_TRUSTED_ORIGINS = [
    "https://digitalmarketingcrm.onrender.com",
    "https://digitalmarketing.thevsoft.com",
]

SPECTACULAR_SETTINGS = {
    "TITLE": "Digital Marketing Platform API",
    "DESCRIPTION": "Production API",
    "VERSION": "1.0.0",
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# ============================================================
# CELERY
# ============================================================

CELERY_BROKER_URL = config(
    "CELERY_BROKER_URL",
)

CELERY_RESULT_BACKEND = config(
    "CELERY_RESULT_BACKEND",
)

CELERY_ACCEPT_CONTENT = [
    "json",
]

CELERY_TASK_SERIALIZER = "json"

CELERY_RESULT_SERIALIZER = "json"

CELERY_TIMEZONE = TIME_ZONE

CELERY_ENABLE_UTC = True

CELERY_TASK_TRACK_STARTED = True

CELERY_TASK_TIME_LIMIT = 30 * 60

CELERY_TASK_SOFT_TIME_LIMIT = 25 * 60

# Minimum spacing between outbound Instagram Graph API requests across workers.
INSTAGRAM_GRAPH_REQUEST_INTERVAL_SECONDS = config(
    "INSTAGRAM_GRAPH_REQUEST_INTERVAL_SECONDS",
    default=1.0,
    cast=float,
)

# Distributed limits for per-media Insights HTTP requests. Reserve global
# capacity across accounts while allowing two overlapping requests per account.
INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT = config(
    "INSIGHTS_REQUESTS_GLOBAL_MAX_IN_FLIGHT",
    default=4,
    cast=int,
)
INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT = config(
    "INSIGHTS_REQUESTS_PER_ACCOUNT_MAX_IN_FLIGHT",
    default=2,
    cast=int,
)

# ============================================================
# CELERY BEAT
# ============================================================

CELERY_BEAT_SCHEDULE = {
    # "daily-insights-dispatcher": {
    #     "task": "apps.insights.tasks.daily_insights_dispatcher_task",
    #     "schedule": crontab(hour=8, minute=0),
    # },
    "reconcile-insights-sync-work": {
        "task": "apps.insights.tasks.reconcile_insights_sync_work_task",
        "schedule": 60.0,
    },
    "dispatch-due-posts": {
        "task": "apps.posts.tasks.dispatch_due_posts_task",
        "schedule": 60.0,
    },
    "cleanup-expired-media-upload-sessions": {
        "task": "apps.posts.tasks.cleanup_expired_media_upload_sessions_task",
        "schedule": 15 * 60.0,
    },
    "recover-stale-r2-video-inspections": {
        "task": "apps.common.tasks.recover_stale_r2_video_inspections_task",
        "schedule": 60.0,
    },
    "recover-facebook-video-stories": {
        "task": "apps.posts.tasks.recover_facebook_video_stories_task",
        "schedule": 60.0,
    },
    "reconcile-ambiguous-instagram-publishes": {
        "task": "apps.posts.tasks.reconcile_ambiguous_instagram_publishes_task",
        "schedule": 300.0,
    },
    "activate-scheduled-subscriptions": {
        "task": ("apps.organizations.tasks." "activate_scheduled_subscriptions_task"),
        "schedule": 60.0,
    },
    "send-plan-expiry-reminders": {
        "task": ("apps.organizations.tasks." "send_plan_expiry_reminders_task"),
        "schedule": 3600.0,
    },
    "expire-due-subscriptions": {
        "task": ("apps.organizations.tasks." "expire_due_subscriptions_task"),
        "schedule": 3600.0,
    },
    "maintain-instagram-tokens": {
        "task": ("apps.integrations.instagram.tasks." "maintain_instagram_tokens_task"),
        "schedule": 3600.0,
    },
    "maintain-meta-tokens": {
        "task": ("apps.integrations.meta.tasks." "maintain_meta_tokens_task"),
        "schedule": 3600.0,
    },
    "monitor-meta-user-data-access-expiry": {
        "task": (
            "apps.integrations.meta.tasks."
            "monitor_meta_user_data_access_expiry_task"
        ),
        "schedule": 6 * 60 * 60.0,
    },
    "cleanup-invitation-oauth-secrets": {
        "task": "apps.social_accounts.tasks.cleanup_invitation_oauth_secrets_task",
        "schedule": 60.0,
    },
}


# ============================================================
# DJANGO CACHE
# ============================================================

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": config(
            "DJANGO_CACHE_REDIS_URL",
        ),
        "OPTIONS": {
            "db": 2,
        },
    },
}
# ============================================================
# META
# ============================================================

META_APP_ID = config(
    "META_APP_ID",
)

META_APP_SECRET = config(
    "META_APP_SECRET",
)

META_GRAPH_API_VERSION = config(
    "META_GRAPH_API_VERSION",
    default="v26.0",
)

META_USER_TOKEN_AUTO_RENEWAL_ENABLED = config(
    "META_USER_TOKEN_AUTO_RENEWAL_ENABLED",
    default=False,
    cast=bool,
)

META_USER_TOKEN_RENEWAL_WINDOW_SECONDS = config(
    "META_USER_TOKEN_RENEWAL_WINDOW_SECONDS",
    default=7 * 24 * 60 * 60,
    cast=int,
)
if META_USER_TOKEN_RENEWAL_WINDOW_SECONDS < 1:
    raise ImproperlyConfigured(
        "META_USER_TOKEN_RENEWAL_WINDOW_SECONDS must be positive."
    )

META_USER_TOKEN_RENEWAL_COOLDOWN_SECONDS = config(
    "META_USER_TOKEN_RENEWAL_COOLDOWN_SECONDS",
    default=24 * 60 * 60,
    cast=int,
)
if META_USER_TOKEN_RENEWAL_COOLDOWN_SECONDS < 1:
    raise ImproperlyConfigured(
        "META_USER_TOKEN_RENEWAL_COOLDOWN_SECONDS must be positive."
    )

META_USER_TOKEN_RENEWAL_REQUIRED_PERMISSIONS = tuple(
    permission.strip()
    for permission in config(
        "META_USER_TOKEN_RENEWAL_REQUIRED_PERMISSIONS",
        default=(
            "read_insights,pages_show_list,business_management,"
            "pages_read_engagement,pages_read_user_content,pages_manage_posts,"
            "public_profile"
        ),
    ).split(",")
    if permission.strip()
)
if not META_USER_TOKEN_RENEWAL_REQUIRED_PERMISSIONS:
    raise ImproperlyConfigured(
        "META_USER_TOKEN_RENEWAL_REQUIRED_PERMISSIONS must not be empty."
    )

META_OAUTH_REDIRECT_URI = config(
    "META_OAUTH_REDIRECT_URI",
    default="",
)

# Invitation OAuth uses a separate callback route so anonymous acceptance
# cannot enter the authenticated direct Facebook callback.
META_INVITATION_OAUTH_REDIRECT_URI = config(
    "META_INVITATION_OAUTH_REDIRECT_URI",
    default="",
)

# Facebook Login for Business configuration.
#
# Login variation, access token type, permissions, and asset selection are
# controlled by the configuration in Meta Developer Dashboard. Django passes
# its ID to Meta through META_BUSINESS_LOGIN_CONFIG_ID. Keep that setting
# aligned with the intended Dashboard configuration.
META_BUSINESS_LOGIN_CONFIG_ID = config(
    "META_BUSINESS_LOGIN_CONFIG_ID",
    default="",
)

# Fernet key used to encrypt Meta access tokens before
# persisting them in the database.
META_CREDENTIAL_ENCRYPTION_KEY = config(
    "META_CREDENTIAL_ENCRYPTION_KEY",
)

# HTTP timeout for Meta Graph API requests.
META_HTTP_TIMEOUT_SECONDS = config(
    "META_HTTP_TIMEOUT_SECONDS",
    default=30,
    cast=int,
)

# Previous Fernet keys remain available while pending Story uploads are rotated.
META_STORY_PREVIOUS_ENCRYPTION_KEYS = [
    key.strip() for key in config("META_STORY_PREVIOUS_ENCRYPTION_KEYS", default="").split(",")
    if key.strip()
]

# ============================================================
# META TOKEN LIFECYCLE
# ============================================================

META_TOKEN_LIFECYCLE_LOCK_TIMEOUT_SECONDS = config(
    "META_TOKEN_LIFECYCLE_LOCK_TIMEOUT_SECONDS",
    default=5 * 60,
    cast=int,
)

FRONTEND_URL = config(
    "FRONTEND_URL",
    default="http://localhost:5173",
)

# ============================================================
# INSTAGRAM
# ============================================================

INSTAGRAM_APP_ID = config(
    "INSTAGRAM_APP_ID",
)

INSTAGRAM_APP_SECRET = config(
    "INSTAGRAM_APP_SECRET",
)

INSTAGRAM_GRAPH_API_VERSION = config(
    "INSTAGRAM_GRAPH_API_VERSION",
    default="v26.0",
)

INSTAGRAM_OAUTH_REDIRECT_URI = config(
    "INSTAGRAM_OAUTH_REDIRECT_URI",
    default="",
)

# Separate callback for anonymous invitation authorization. The direct OAuth
# callback remains configured by INSTAGRAM_OAUTH_REDIRECT_URI.
INSTAGRAM_INVITATION_OAUTH_REDIRECT_URI = config(
    "INSTAGRAM_INVITATION_OAUTH_REDIRECT_URI",
    default="",
)

INSTAGRAM_OAUTH_STATE_MAX_AGE_SECONDS = config(
    "INSTAGRAM_OAUTH_STATE_MAX_AGE_SECONDS",
    default=600,
    cast=int,
)

INSTAGRAM_HTTP_TIMEOUT_SECONDS = config(
    "INSTAGRAM_HTTP_TIMEOUT_SECONDS",
    default=30,
    cast=int,
)

INSTAGRAM_TOKEN_REFRESH_WINDOW_SECONDS = config(
    "INSTAGRAM_TOKEN_REFRESH_WINDOW_SECONDS",
    default=7 * 24 * 60 * 60,
    cast=int,
)
# ============================================================
# GROQ AI
# ============================================================

GROQ_API_KEY = config("GROQ_API_KEY")
GROQ_MODEL = config("GROQ_MODEL")
GROQ_VISION_MODEL = config(
    "GROQ_VISION_MODEL",
    default="qwen/qwen3.8-27b",
)

AI_CAPTION_MAX_RAW_IMAGE_BYTES = config(
    "AI_CAPTION_MAX_RAW_IMAGE_BYTES",
    default=30 * 1024 * 1024,
    cast=int,
)
AI_CAPTION_MAX_IMAGE_BYTES = config(
    "AI_CAPTION_MAX_IMAGE_BYTES",
    default=14 * 1024 * 1024,
    cast=int,
)
AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES = config(
    "AI_CAPTION_MAX_NORMALIZED_IMAGE_BYTES",
    default=AI_CAPTION_MAX_IMAGE_BYTES,
    cast=int,
)
AI_CAPTION_MAX_DATA_URL_BYTES = config(
    "AI_CAPTION_MAX_DATA_URL_BYTES",
    default=18_000_000,
    cast=int,
)
AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES = config(
    "AI_CAPTION_MAX_GROQ_REQUEST_BODY_BYTES",
    default=19_000_000,
    cast=int,
)
AI_CAPTION_MAX_IMAGE_PIXELS = config(
    "AI_CAPTION_MAX_IMAGE_PIXELS",
    default=20_000_000,
    cast=int,
)
AI_CAPTION_MAX_IMAGE_DIMENSION = config(
    "AI_CAPTION_MAX_IMAGE_DIMENSION",
    default=8_000,
    cast=int,
)
AI_CAPTION_MAX_HISTORY_MESSAGES = config(
    "AI_CAPTION_MAX_HISTORY_MESSAGES",
    default=12,
    cast=int,
)
AI_CAPTION_MAX_MESSAGE_LENGTH = config(
    "AI_CAPTION_MAX_MESSAGE_LENGTH",
    default=2_000,
    cast=int,
)
AI_CAPTION_MAX_HASHTAGS = config(
    "AI_CAPTION_MAX_HASHTAGS",
    default=30,
    cast=int,
)
AI_CAPTION_GROQ_TIMEOUT_SECONDS = config(
    "AI_CAPTION_GROQ_TIMEOUT_SECONDS",
    default=45,
    cast=int,
)
GEMINI_API_KEY = config("GEMINI_API_KEY", default="")
GEMINI_MODEL = config("GEMINI_MODEL", default="gemini-3.5-flash-lite")
AI_CAPTION_GEMINI_TIMEOUT_SECONDS = config(
    "AI_CAPTION_GEMINI_TIMEOUT_SECONDS",
    default=45,
    cast=int,
)
AI_CAPTION_MAX_COMPLETION_TOKENS = config(
    "AI_CAPTION_MAX_COMPLETION_TOKENS",
    default=1_200,
    cast=int,
)


# ============================================================
# BREVO
# ============================================================

BREVO_API_KEY = config(
    "BREVO_API_KEY",
)

BREVO_SENDER_EMAIL = config(
    "BREVO_SENDER_EMAIL",
)

BREVO_SENDER_NAME = config(
    "BREVO_SENDER_NAME",
    default="Digital Marketing Platform",
)

# ------------------------------------------------------------
# Transactional Email Templates
# ------------------------------------------------------------

BREVO_TEMPLATE_WELCOME = config(
    "BREVO_TEMPLATE_WELCOME",
    cast=int,
)

BREVO_TEMPLATE_EXPIRY_REMINDER = config(
    "BREVO_TEMPLATE_EXPIRY_REMINDER",
    cast=int,
)

BREVO_TEMPLATE_EXPIRED = config(
    "BREVO_TEMPLATE_EXPIRED",
    cast=int,
)

BREVO_TEMPLATE_RENEWED = config(
    "BREVO_TEMPLATE_RENEWED",
    cast=int,
)

BREVO_TEMPLATE_ACTIVATED = config(
    "BREVO_TEMPLATE_ACTIVATED",
    cast=int,
)

BREVO_TEMPLATE_CANCELLED = config(
    "BREVO_TEMPLATE_CANCELLED",
    cast=int,
)

BREVO_TEMPLATE_SOCIAL_ACCOUNT_INVITATION = config(
    "BREVO_TEMPLATE_SOCIAL_ACCOUNT_INVITATION",
    default=0,
    cast=int,
)


# Low-level HTTP debug output can include credential-bearing request details.
# Filter these loggers before records propagate to Celery or application handlers.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "credential_redaction": {
            "()": "config.log_filters.CredentialRedactionFilter",
        },
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "formatters": {
        "gemini_diagnostic": {
            "class": "config.log_filters.GeminiDiagnosticFormatter",
            "format": (
                "request_id=%(request_id)s "
                "operation=%(operation)s "
                "failure_category=%(failure_category)s "
                "processing_stage=%(processing_stage)s "
                "exception_class=%(exception_class)s "
                "http_status=%(http_status)s "
                "provider_status=%(provider_status)s "
                "schema_field_paths=%(schema_field_paths)s "
                "schema_reasons=%(schema_reasons)s "
                "pydantic_error_paths=%(pydantic_error_paths)s "
                "pydantic_error_types=%(pydantic_error_types)s "
                "pydantic_error_kinds=%(pydantic_error_kinds)s"
            ),
        },
        "gemini_performance": {
            "class": "config.log_filters.GeminiPerformanceFormatter",
        },
    },
    "handlers": {
        "meta_diagnostics_console": {
            "class": "logging.StreamHandler",
            "level": "INFO",
            "filters": ["require_debug_true", "credential_redaction"],
        },
        "meta_maintenance_console": {
            "class": "logging.StreamHandler",
            "level": "INFO",
            "filters": ["credential_redaction"],
        },
        "report_error_console": {
            "class": "logging.StreamHandler",
            "level": "ERROR",
            "filters": ["credential_redaction"],
        },
        "gemini_diagnostic_console": {
            "class": "logging.StreamHandler",
            "level": "ERROR",
            "filters": ["credential_redaction"],
            "formatter": "gemini_diagnostic",
        },
        "gemini_performance_console": {
            "class": "logging.StreamHandler",
            "level": "INFO",
            "formatter": "gemini_performance",
        },
        "insights_performance_console": {
            "class": "logging.StreamHandler",
            "level": "INFO",
        },
    },
    "loggers": {
        "apps.integrations.meta.services": {
            "handlers": ["meta_diagnostics_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.integrations.meta.tasks": {
            "handlers": ["meta_maintenance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.integrations.meta.lifecycle": {
            "handlers": ["meta_maintenance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.reports.rendering": {
            "handlers": ["report_error_console"],
            "level": "ERROR",
            "propagate": False,
        },
        "apps.ai.vision_client": {
            "handlers": ["report_error_console"],
            "level": "ERROR",
            "propagate": False,
        },
        "apps.ai.gemini_client": {
            "handlers": ["gemini_diagnostic_console"],
            "level": "ERROR",
            "propagate": False,
        },
        "apps.ai.gemini_performance": {
            "handlers": ["gemini_performance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.insights.performance": {
            "handlers": ["insights_performance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.insights.sync_performance": {
            "handlers": ["insights_performance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.insights.sync_lifecycle": {
            "handlers": ["insights_performance_console"],
            "level": "INFO",
            "propagate": False,
        },
        "urllib3.connectionpool": {
            "filters": ["credential_redaction"],
        },
        "urllib3.connection": {
            "filters": ["credential_redaction"],
        },
        "requests.packages.urllib3.connectionpool": {
            "filters": ["credential_redaction"],
        },
        "http.client": {
            "filters": ["credential_redaction"],
        },
    },
}
