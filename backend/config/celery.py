# import os

# from celery import Celery

# selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")
# if selected_settings == "ci_settings" and os.environ.get("CI", "").lower() != "true":
#     os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
# else:
#     os.environ.setdefault(
#         "DJANGO_SETTINGS_MODULE",
#         "config.settings.development",
#     )


# app = Celery(
#     "digital_marketing_platform",
# )


# app.config_from_object(
#     "django.conf:settings",
#     namespace="CELERY",
# )


# app.autodiscover_tasks()

import os

from celery import Celery

selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")

if selected_settings == "ci_settings" and os.environ.get("CI", "").lower() != "true":
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
else:
    os.environ.setdefault(
        "DJANGO_SETTINGS_MODULE",
        "config.settings.production",
    )


app = Celery(
    "digital_marketing_platform",
)


app.config_from_object(
    "django.conf:settings",
    namespace="CELERY",
)


app.autodiscover_tasks()
