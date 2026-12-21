from dataclasses import replace

from django.conf import settings

from apps.common.media_storage.exceptions import MediaStorageConfigurationError
from apps.common.media_storage.r2 import R2Configuration, R2MediaStorage


def profile_staging_storage():
    """Use a separately provisioned private bucket for unverified uploads."""
    config = R2Configuration.from_django_settings()
    bucket = settings.R2_PROFILE_STAGING_BUCKET_NAME
    access_key = settings.R2_PROFILE_STAGING_ACCESS_KEY_ID
    secret = settings.R2_PROFILE_STAGING_SECRET_ACCESS_KEY
    if (
        not bucket or bucket == config.bucket_name or "/" in bucket or "\\" in bucket
        or not access_key or not secret
    ):
        raise MediaStorageConfigurationError("Private profile staging is not configured.")
    return R2MediaStorage(configuration=replace(
        config, bucket_name=bucket, access_key_id=access_key,
        secret_access_key=secret, public_url="",
    ))
