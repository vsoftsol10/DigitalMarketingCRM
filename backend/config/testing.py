"""Test runner for the explicitly authorized existing Supabase test database."""

from django.conf import settings
from django.core.management import call_command
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.test.runner import DiscoverRunner


_TEST_DATABASE_NAME = "test_postgres"
_DEFAULT_ALIAS = "default"


class ExistingSupabaseTestRunner(DiscoverRunner):
    """Run tests on test_postgres without Django CREATE/DROP database setup."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._database_setup_state = {"uses_test_database": False}

    def _verify_database_target(self):
        configured_aliases = set(settings.DATABASES)
        if configured_aliases != {_DEFAULT_ALIAS}:
            raise ImproperlyConfigured(
                "Integration tests require exactly the default database alias."
            )

        database_config = settings.DATABASES[_DEFAULT_ALIAS]
        test_config = database_config.get("TEST") or {}
        if database_config.get("NAME") != _TEST_DATABASE_NAME:
            raise ImproperlyConfigured(
                "Integration tests may connect only to test_postgres."
            )
        if test_config.get("NAME") != _TEST_DATABASE_NAME:
            raise ImproperlyConfigured(
                "The configured Django test database must be test_postgres."
            )
        if test_config.get("MIRROR"):
            raise ImproperlyConfigured(
                "Database mirrors are not allowed for integration tests."
            )
        if self.parallel > 1:
            raise ImproperlyConfigured(
                "Django parallel test databases are disabled for this runner."
            )

        connection = connections[_DEFAULT_ALIAS]
        if connection.settings_dict.get("NAME") != _TEST_DATABASE_NAME:
            raise ImproperlyConfigured(
                "The active Django connection is not configured for test_postgres."
            )
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            actual_database = cursor.fetchone()[0]
        if actual_database != _TEST_DATABASE_NAME:
            raise ImproperlyConfigured(
                "PostgreSQL identity check failed; expected test_postgres."
            )

    def setup_databases(self, **kwargs):
        """Migrate and clean the existing test DB without create/drop helpers."""
        aliases = kwargs.get("aliases") or {}
        unexpected_aliases = set(aliases) - {_DEFAULT_ALIAS}
        if unexpected_aliases:
            raise ImproperlyConfigured(
                "Integration tests may use only the default database alias."
            )
        if not aliases:
            self._database_setup_state = {"uses_test_database": False}
            return self._database_setup_state

        self._verify_database_target()
        self._database_setup_state = {
            "uses_test_database": True,
            "serialized_aliases": set(kwargs.get("serialized_aliases") or ()),
        }

        # Each management command is pinned to default, whose NAME has already
        # been verified as test_postgres. No maintenance connection is opened.
        self._verify_database_target()
        call_command(
            "migrate",
            database=_DEFAULT_ALIAS,
            interactive=False,
            run_syncdb=True,
            verbosity=max(self.verbosity - 1, 0),
        )
        self._verify_database_target()
        call_command(
            "flush",
            database=_DEFAULT_ALIAS,
            interactive=False,
            verbosity=0,
        )
        self._verify_database_target()

        if _DEFAULT_ALIAS in self._database_setup_state["serialized_aliases"]:
            connection = connections[_DEFAULT_ALIAS]
            self._verify_database_target()
            connection._test_serialized_contents = connection.creation.serialize_db_to_string()
        return self._database_setup_state

    def run_checks(self, databases=None):
        if self._database_setup_state["uses_test_database"]:
            self._verify_database_target()
        result = super().run_checks(databases)
        if self._database_setup_state["uses_test_database"]:
            self._verify_database_target()
        return result

    def run_suite(self, suite, **kwargs):
        if self._database_setup_state["uses_test_database"]:
            self._verify_database_target()
        return super().run_suite(suite, **kwargs)

    def teardown_databases(self, old_config, **kwargs):
        """Verify identity only; retain schema and never drop the test database."""
        if old_config.get("uses_test_database"):
            self._verify_database_target()
