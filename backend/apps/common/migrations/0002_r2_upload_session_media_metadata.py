from django.db import migrations, models


def populate_media_type(apps, schema_editor):
    R2UploadSession = apps.get_model("common", "R2UploadSession")
    alias = schema_editor.connection.alias
    R2UploadSession.objects.using(alias).filter(
        content_type__startswith="image/"
    ).update(media_type="IMAGE")
    R2UploadSession.objects.using(alias).filter(
        content_type__startswith="video/"
    ).update(media_type="VIDEO")


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0001_r2_upload_sessions"),
    ]

    operations = [
        migrations.AddField(
            model_name="r2uploadsession",
            name="media_type",
            field=models.CharField(
                choices=[("IMAGE", "Image"), ("VIDEO", "Video")],
                max_length=10,
                null=True,
                blank=True,
            ),
        ),
        migrations.RunPython(
            code=populate_media_type,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="r2uploadsession",
            name="media_type",
            field=models.CharField(
                choices=[("IMAGE", "Image"), ("VIDEO", "Video")],
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="r2uploadsession",
            name="metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
