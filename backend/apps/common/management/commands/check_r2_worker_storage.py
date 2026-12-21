from uuid import UUID

from celery.exceptions import TimeoutError as CeleryTimeoutError
from django.core.management.base import BaseCommand, CommandError

from apps.common.tasks import r2_worker_storage_diagnostic_task


class Command(BaseCommand):
    help = "Verify R2 object metadata access from a running Celery worker."

    def add_arguments(self, parser):
        parser.add_argument("upload_id", help="UUID of an existing R2 upload session")
        parser.add_argument("--timeout", type=int, default=45)

    def handle(self, *args, **options):
        try:
            upload_id = str(UUID(options["upload_id"]))
        except (TypeError, ValueError, AttributeError):
            raise CommandError("upload_id must be a valid UUID.") from None
        timeout = options["timeout"]
        if timeout < 1 or timeout > 300:
            raise CommandError("--timeout must be between 1 and 300 seconds.")

        result = r2_worker_storage_diagnostic_task.apply_async(args=[upload_id])
        try:
            report = result.get(timeout=timeout, propagate=False)
        except CeleryTimeoutError:
            raise CommandError(
                "No worker diagnostic result was received before timeout. "
                "Check that a worker is online and that Celery results are enabled."
            ) from None
        except Exception as exc:
            raise CommandError(
                f"Worker diagnostic could not be retrieved ({type(exc).__name__})."
            ) from None

        if not isinstance(report, dict):
            raise CommandError("Worker returned an invalid diagnostic response.")

        self.stdout.write(f"DJANGO_SETTINGS_MODULE={report['settings_module']}")
        for name, present in report["settings_present"].items():
            self.stdout.write(f"{name}_PRESENT={str(present).lower()}")
        self.stdout.write(f"R2_BUCKET_NAME={report['bucket_name'] or '(empty)'}")
        self.stdout.write(
            f"R2_CONFIGURATION_VALID={str(report['configuration_valid']).lower()}"
        )
        self.stdout.write(f"BOTO3_AVAILABLE={str(report['boto3_available']).lower()}")
        self.stdout.write(
            "R2_METADATA_RETRIEVAL_OK="
            f"{str(report['metadata_retrieval_ok']).lower()}"
        )
        if report["error_type"]:
            self.stdout.write(f"ERROR_TYPE={report['error_type']}")

        if not report["configuration_valid"] or not report["metadata_retrieval_ok"]:
            raise CommandError("Worker R2 metadata access check failed.")
