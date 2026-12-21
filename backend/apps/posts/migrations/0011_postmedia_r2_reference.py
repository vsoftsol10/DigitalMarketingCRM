import django.db.models.deletion
import apps.posts.storage
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0001_r2_upload_sessions"),
        ("posts", "0010_postplatform_content_type_uniqueness"),
    ]

    operations = [
        migrations.AlterField(
            model_name="postmedia",
            name="file",
            field=models.FileField(
                blank=True,
                max_length=1024,
                storage=apps.posts.storage.PostMediaCloudinaryStorage(),
                upload_to="posts/%Y/%m/%d/",
            ),
        ),
        migrations.AddField(
            model_name="postmedia",
            name="storage_provider",
            field=models.CharField(
                choices=[("CLOUDINARY", "Cloudinary"), ("R2", "Cloudflare R2")],
                db_index=True,
                default="CLOUDINARY",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="postmedia",
            name="r2_upload_session",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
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
                    )
                    | models.Q(
                        storage_provider="R2",
                        r2_upload_session__isnull=False,
                    )
                ),
                name="post_media_provider_reference_valid",
            ),
        ),
        migrations.AddIndex(
            model_name="postmedia",
            index=models.Index(
                fields=["storage_provider"],
                name="post_media_provider_idx",
            ),
        ),
    ]
