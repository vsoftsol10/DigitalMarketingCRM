export function buildCreatePostPayload(data, accounts = []) {
  const media = Array.isArray(data.media) ? data.media : [];

  const socialAccountIds = Array.isArray(data.social_account_ids)
    ? data.social_account_ids.filter(Boolean)
    : [];

  const platformContentTypes =
    data.platform_content_types &&
    typeof data.platform_content_types === "object"
      ? data.platform_content_types
      : {};

  const accountById = new Map(
    accounts.map((account) => [account?.id, account]),
  );

  return {
    // The organization is intentionally omitted: the backend resolves it from
    // the organization-scoped endpoint URL.
    targets: (() => {
      const targets = [];
      const targetKeys = new Set();

      socialAccountIds.forEach((socialAccountId) => {
        const platform = accountById.get(socialAccountId)?.platform || "";
        const rawContentTypes = platformContentTypes[platform];
        const contentTypes = Array.isArray(rawContentTypes)
          ? rawContentTypes
          : rawContentTypes
            ? [rawContentTypes]
            : [];

        contentTypes.forEach((contentType) => {
          if (!contentType) return;
          const targetKey = `${socialAccountId}:${contentType}`;
          if (targetKeys.has(targetKey)) return;
          targetKeys.add(targetKey);
          targets.push({
            social_account: socialAccountId,
            content_type: contentType,
          });
        });
      });

      return targets;
    })(),

    // ==========================================================
    // MEDIA
    // ==========================================================

    media: media.map((item) => ({
      file: item.file,
      media_type: String(item.type || "").toUpperCase(),
      upload_session_id: item.uploadSessionId || null,
    })),

    mediaAssetIds: media
      .map((item) => item.uploadSessionId)
      .filter(Boolean),

    // ==========================================================
    // CAPTION
    // ==========================================================

    caption: data.caption,

    publish_type: data.publish_type,
    publish_date: data.publish_type === "SCHEDULE" ? data.publish_date : null,
    publish_time: data.publish_type === "SCHEDULE" ? data.publish_time : null,
    timezone: data.timezone,
  };
}
