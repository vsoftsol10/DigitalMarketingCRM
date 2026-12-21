from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0003_profile_image_final_key")]

    operations = [
        migrations.AddField(
            model_name="profileimageuploadsession", name="staging_is_private",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="profileimageuploadsession", name="processing_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="profileimageuploadsession", name="processing_lease_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="profileimageuploadsession", name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"), ("PROCESSING", "Processing"),
                    ("COMPLETED", "Completed"), ("FAILED", "Failed"), ("EXPIRED", "Expired"),
                ],
                db_index=True, default="PENDING", max_length=20,
            ),
        ),
    ]
