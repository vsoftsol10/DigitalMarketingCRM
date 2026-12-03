"""Settings for explicitly authorized Insights infrastructure integration tests."""

from copy import deepcopy
from .development import *  # noqa: F403


# Keep the application's normal DATABASE_URL target unchanged. This settings
# module itself points Django's only connection at the authorized test DB so
# even test setup and checks cannot inherit the application's postgres NAME.
DATABASES = deepcopy(DATABASES)  # noqa: F405
DATABASES["default"]["NAME"] = "test_postgres"
DATABASES["default"].setdefault("TEST", {})["NAME"] = "test_postgres"  # noqa: F405

# The standard PostgreSQL test setup uses a maintenance connection for
# CREATE/DROP DATABASE. This runner operates directly on the existing test DB.
TEST_RUNNER = "config.testing.ExistingSupabaseTestRunner"
