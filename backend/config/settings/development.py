import os

import dj_database_url
from decouple import RepositoryEnv
from django.core.exceptions import ImproperlyConfigured

from .base import *

DEBUG = True


def _development_database_from_env_file():
    env_file = BASE_DIR / ".env"
    try:
        file_config = RepositoryEnv(str(env_file))
        database_url = file_config["DATABASE_URL"]
    except Exception:
        raise ImproperlyConfigured(
            "backend/.env must define DATABASE_URL for development."
        ) from None

    try:
        database = dj_database_url.parse(
            database_url,
            conn_max_age=0,
            ssl_require=True,
        )
    except Exception:
        raise ImproperlyConfigured(
            "backend/.env DATABASE_URL must be a valid PostgreSQL URL."
        ) from None

    host = (database.get("HOST") or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        raise ImproperlyConfigured(
            "Development DATABASE_URL must not point to localhost."
        )
    if not (host.endswith(".supabase.co") or host.endswith(".pooler.supabase.com")):
        raise ImproperlyConfigured(
            "Development DATABASE_URL must point to the configured Supabase database."
        )
    if (
        database.get("ENGINE") != "django.db.backends.postgresql"
        or not database.get("NAME")
    ):
        raise ImproperlyConfigured(
            "Development DATABASE_URL must identify a PostgreSQL database."
        )
    return database


# The workflow's temporary ci_settings module uses its isolated DATABASE_URL.
# All other development imports use backend/.env, regardless of stale DB variables.
is_workflow_ci = (
    os.environ.get("CI", "").lower() == "true"
    and os.environ.get("DJANGO_SETTINGS_MODULE") == "ci_settings"
)
if not is_workflow_ci:
    DATABASES = {"default": _development_database_from_env_file()}
