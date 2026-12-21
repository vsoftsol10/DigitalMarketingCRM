from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0002_profile_image_r2_uploads"),
    ]

    operations = [
        migrations.AddField(
            model_name="profileimageuploadsession",
            name="final_object_key",
            field=models.CharField(blank=True, default="", max_length=512),
        ),
    ]
