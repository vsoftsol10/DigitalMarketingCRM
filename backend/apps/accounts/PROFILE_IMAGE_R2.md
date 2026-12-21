# Profile image uploads

Unverified uploads use a separate R2 bucket. Provision it in the same account,
disable its r2.dev URL and all public custom domains, and grant a separate S3
credential access only to this bucket. Configure the backend with
`R2_PROFILE_STAGING_BUCKET_NAME`, `R2_PROFILE_STAGING_ACCESS_KEY_ID` and
`R2_PROFILE_STAGING_SECRET_ACCESS_KEY`. The bucket must differ from
`R2_BUCKET_NAME`. The application cannot verify public-access settings using
these S3 credentials. Verify privacy independently before enabling uploads.
Configure CORS for browser PUTs to the staging bucket. Final images use the
existing R2 bucket and `R2_PUBLIC_URL`.

The API signs the declared MIME type and exact length. Browsers set
Content-Length themselves. Verify signed requests and mismatched lengths against
live R2. Each user has separate creation and completion limits configured by
`PROFILE_IMAGE_UPLOAD_CREATE_PER_MINUTE` and
`PROFILE_IMAGE_UPLOAD_COMPLETE_PER_MINUTE`. Redis must be available under the
default fail-closed rate limit policy.

Completion claims a lease in a short transaction, then reads and re-encodes the
image outside the transaction. Each lease uses a unique final key. Only the
current lease may commit that key to a completed session. A crash or database
failure can leave an unreferenced final object. Retrying after the lease expires
uses a new key and cannot attach the abandoned object. The lease duration is
controlled by `PROFILE_IMAGE_PROCESSING_LEASE_SECONDS`.
No media is deleted by this flow. Review staging lifecycle rules separately.

## Legacy references

Run the read-only command `python manage.py audit_profile_image_staging` to
identify possible references to the older public staging paths. The original
implementation used `users/<user>/profile/<uuid>.<ext>` and the subsequent
implementation used `users/<user>/profile/uploads/<uuid>.<ext>`. Current final
keys use `users/<user>/profile/final/`. The command reports user IDs and a
count without printing URLs or object keys.

If affected records exist, allow old signed URLs to expire or revoke the
credential that issued them. For each approved record, read the old object,
validate and sanitize it, upload to a fresh final key, and update the user
only if the original reference still matches under a user-row lock. Keep the
old object. Review failures and concurrent profile changes before retrying.
This conversion is a separate operational action and is not performed here.
