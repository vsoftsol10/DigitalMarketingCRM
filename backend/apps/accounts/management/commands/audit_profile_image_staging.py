from django.core.management.base import BaseCommand

from apps.accounts.models import User


def is_legacy_staging_reference(key):
    parts = (key or "").split("/")
    # Earlier profile uploads used users/<id>/profile/<uuid> or
    # users/<id>/profile/uploads/<uuid>. Final references use profile/final/.
    return (
        len(parts) >= 4 and parts[0] == "users" and parts[2] == "profile"
        and (len(parts) == 4 or (len(parts) == 5 and parts[3] == "uploads"))
    )


class Command(BaseCommand):
    help = "Read-only audit of profile references that may point to writable staging keys."

    def handle(self, *args, **options):
        count = 0
        rows = User.objects.exclude(profile_image_r2_key="").values_list(
            "id", "profile_image_r2_key"
        )
        for user_id, key in rows.iterator(chunk_size=1000):
            if is_legacy_staging_reference(key):
                count += 1
                self.stdout.write(f"Potential legacy staging reference for user {user_id}")
        self.stdout.write(f"Potentially affected profiles: {count}")
