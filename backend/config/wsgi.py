# """
# WSGI config for config project.

# It exposes the WSGI callable as a module-level variable named ``application``.

# For more information on this file, see
# https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
# """

# import os

# from django.core.wsgi import get_wsgi_application

# selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")
# if selected_settings == "ci_settings" and os.environ.get("CI", "").lower() != "true":
#     os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
# else:
#     os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

# application = get_wsgi_application()


"""
WSGI config for config project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")

if selected_settings == "ci_settings" and os.environ.get("CI", "").lower() != "true":
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
else:
    os.environ.setdefault(
        "DJANGO_SETTINGS_MODULE",
        "config.settings.production",
    )


application = get_wsgi_application()
