import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("organizations", "0017_active_organization_name_unique"),
    ]

    operations = [
        migrations.CreateModel(
            name="R2UploadSession",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("is_deleted", models.BooleanField(default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("object_key", models.CharField(max_length=512, unique=True)),
                ("original_filename", models.CharField(max_length=255)),
                ("content_type", models.CharField(max_length=100)),
                ("expected_size", models.PositiveBigIntegerField()),
                ("actual_size", models.PositiveBigIntegerField(blank=True, null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[("CREATED", "Created"), ("COMPLETED", "Completed"), ("EXPIRED", "Expired")],
                        db_index=True,
                        default="CREATED",
                        max_length=20,
                    ),
                ),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="r2_upload_sessions",
                        to="organizations.organization",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="r2_upload_sessions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"db_table": "r2_upload_sessions"},
        ),
        migrations.AddIndex(
            model_name="r2uploadsession",
            index=models.Index(fields=["organization", "status"], name="r2_upload_org_status_idx"),
        ),
        migrations.AddIndex(
            model_name="r2uploadsession",
            index=models.Index(fields=["user", "expires_at"], name="r2_upload_user_expiry_idx"),
        ),
    ]
