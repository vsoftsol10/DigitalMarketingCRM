from django.core.management.base import BaseCommand, CommandError

from apps.common.media_storage import (
    MediaStorageConfigurationError,
    MediaStorageError,
)
from apps.common.media_storage.r2 import R2MediaStorage


class Command(BaseCommand):
    help = "Check R2 credentials and bucket access without modifying objects."

    def handle(self, *args, **options):
        try:
            storage = R2MediaStorage()
            storage.check_bucket_access()
        except (MediaStorageConfigurationError, MediaStorageError) as exc:
            raise CommandError(str(exc)) from None

        self.stdout.write(
            self.style.SUCCESS(
                f"R2 bucket access verified: {storage.configuration.bucket_name}"
            )
        )
