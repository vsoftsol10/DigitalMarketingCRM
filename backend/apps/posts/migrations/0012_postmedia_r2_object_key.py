import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("posts", "0011_postmedia_r2_reference"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="postmedia",
            name="post_media_provider_reference_valid",
        ),
        migrations.AddField(
            model_name="postmedia",
            name="r2_object_key",
            field=models.CharField(blank=True, default="", max_length=512),
        ),
        migrations.AlterField(
            model_name="postmedia",
            name="r2_upload_session",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="post_media",
                to="common.r2uploadsession",
            ),
        ),
        migrations.AddConstraint(
            model_name="postmedia",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        storage_provider="CLOUDINARY",
                        r2_upload_session__isnull=True,
                        r2_object_key="",
                    )
                    | models.Q(
                        storage_provider="R2",
                        r2_object_key__gt="",
                    )
                ),
                name="post_media_provider_reference_valid",
            ),
        ),
    ]
