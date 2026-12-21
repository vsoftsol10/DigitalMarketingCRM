from django.db import migrations, models


def migrate_created_sessions(apps, schema_editor):
    R2UploadSession = apps.get_model("common", "R2UploadSession")
    R2UploadSession.objects.using(schema_editor.connection.alias).filter(
        status="CREATED"
    ).update(status="PENDING")


class Migration(migrations.Migration):
    dependencies = [("common", "0002_r2_upload_session_media_metadata")]

    operations = [
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_worker_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_lease_expires_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_error_code",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_error_message",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="processing_retryable",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(migrate_created_sessions, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="r2uploadsession",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"),
                    ("PROCESSING", "Processing"),
                    ("COMPLETED", "Completed"),
                    ("FAILED", "Failed"),
                    ("EXPIRED", "Expired"),
                ],
                db_index=True,
                default="PENDING",
                max_length=20,
            ),
        ),
    ]
