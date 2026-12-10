from django.db import migrations, models
from django.db.models import Count, Q


def ensure_active_target_pairs_are_unique(apps, schema_editor):
    PostPlatform = apps.get_model("posts", "PostPlatform")
    duplicates = (
        PostPlatform.objects.using(schema_editor.connection.alias)
        .filter(is_deleted=False, social_account__isnull=False)
        .values("post_id", "social_account_id", "content_type")
        .annotate(target_count=Count("id"))
        .filter(target_count__gt=1)
    )
    if duplicates.exists():
        raise RuntimeError(
            "Cannot add account/content-type uniqueness while duplicate active "
            "PostPlatform targets exist. Resolve duplicate pairs before migrating."
        )


def ensure_rollback_will_preserve_targets(apps, schema_editor):
    PostPlatform = apps.get_model("posts", "PostPlatform")
    duplicate_accounts = (
        PostPlatform.objects.using(schema_editor.connection.alias)
        .filter(is_deleted=False, social_account__isnull=False)
        .values("post_id", "social_account_id")
        .annotate(target_count=Count("id"))
        .filter(target_count__gt=1)
    )
    if duplicate_accounts.exists():
        raise RuntimeError(
            "Cannot roll back account/content-type targets to the previous "
            "one-target-per-account constraint without removing delivery targets."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("posts", "0009_expand_post_media_file_reference"),
    ]

    operations = [
        migrations.RunPython(
            ensure_active_target_pairs_are_unique,
            migrations.RunPython.noop,
        ),
        migrations.RemoveConstraint(
            model_name="postplatform",
            name="unique_active_post_social_account",
        ),
        migrations.AddConstraint(
            model_name="postplatform",
            constraint=models.UniqueConstraint(
                fields=("post", "social_account", "content_type"),
                condition=Q(is_deleted=False, social_account__isnull=False),
                name="unique_active_post_account_content_type",
            ),
        ),
        migrations.RunPython(
            migrations.RunPython.noop,
            ensure_rollback_will_preserve_targets,
        ),
    ]
