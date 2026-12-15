import { useEffect, useMemo } from "react";

import { Alert, Box, Grid, Stack, Typography } from "@mui/material";

import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";

import { useFormContext } from "react-hook-form";

import SectionCard from "./SectionCard";
import SocialAccountCard from "./SocialAccountCard";
import PostLoadingState from "./PostLoadingState";
import PostErrorState from "./PostErrorState";
import PostEmptyState from "./PostEmptyState";
import { postAlertSx } from "./postUiSx";

import { PLATFORM_IDS } from "../../../constants/platforms/platformCapabilities";

import {
  getPlatformStates,
  retainSelectedAccountIds,
} from "../../../utils/post/platformCapability.utils";

import { TYPOGRAPHY } from "../../../theme/typography";

// ============================================================
// SUPPORTED PLATFORMS
// ============================================================

const SUPPORTED_PLATFORM_IDS = new Set([
  PLATFORM_IDS.INSTAGRAM,
  PLATFORM_IDS.FACEBOOK,
  PLATFORM_IDS.LINKEDIN,
  PLATFORM_IDS.YOUTUBE,
]);

// ============================================================
// PLATFORM ORDER
// ============================================================

const PLATFORM_ORDER = [
  PLATFORM_IDS.INSTAGRAM,
  PLATFORM_IDS.FACEBOOK,
  PLATFORM_IDS.LINKEDIN,
  PLATFORM_IDS.YOUTUBE,
];

// ============================================================
// PLATFORM LABELS
// ============================================================

const PLATFORM_LABELS = {
  [PLATFORM_IDS.INSTAGRAM]: "Instagram",
  [PLATFORM_IDS.FACEBOOK]: "Facebook",
  [PLATFORM_IDS.LINKEDIN]: "LinkedIn",
  [PLATFORM_IDS.YOUTUBE]: "YouTube",
};

// ============================================================
// COMPONENT
// ============================================================

export default function PlatformSection({
  platforms = [],
  accounts = [],
  accountsLoading = false,
  accountsRefreshing = false,
  accountsError = null,
  accountsLoadedSuccessfully = false,
  onRetryAccounts,
}) {
  const {
    watch,
    setValue,
    clearErrors,
    formState: { errors },
  } = useFormContext();

  // ==========================================================
  // FORM STATE
  // ==========================================================

  const organizationId = watch("organization") || "";

  const selectedPlatforms = watch("platforms") || [];

  const selectedAccountIds = watch("social_account_ids") || [];

  const platformContentTypes = watch("platform_content_types") || {};

  const media = watch("media") || [];

  // ==========================================================
  // PLATFORM CAPABILITY MAP
  // ==========================================================

  const capabilityMap = useMemo(() => {
    const states = getPlatformStates({
      media,
    });

    return new Map(states.map((item) => [item.platform, item]));
  }, [media]);

  // ==========================================================
  // PLATFORM DEFINITIONS
  // ==========================================================

  const platformMap = useMemo(() => {
    return new Map(
      platforms
        .filter((platform) => SUPPORTED_PLATFORM_IDS.has(platform?.id))
        .map((platform) => [platform.id, platform]),
    );
  }, [platforms]);

  // ==========================================================
  // ORGANIZATION ACCOUNTS
  // ==========================================================

  const organizationAccounts = useMemo(() => {
    if (!organizationId || !Array.isArray(accounts)) {
      return [];
    }

    return accounts
      .filter(
        (account) =>
          account?.organizationId === organizationId &&
          SUPPORTED_PLATFORM_IDS.has(account?.platform) &&
          account?.connected !== false,
      )
      .sort((a, b) => {
        const platformA = PLATFORM_ORDER.indexOf(a?.platform);

        const platformB = PLATFORM_ORDER.indexOf(b?.platform);

        if (platformA !== platformB) {
          return platformA - platformB;
        }

        const nameA = a?.accountName || a?.pageName || a?.username || "";

        const nameB = b?.accountName || b?.pageName || b?.username || "";

        return nameA.localeCompare(nameB);
      });
  }, [accounts, organizationId]);

  // ==========================================================
  // GROUP ACCOUNTS BY PLATFORM
  // ==========================================================

  const accountsByPlatform = useMemo(() => {
    const grouped = new Map();

    organizationAccounts.forEach((account) => {
      const platformId = account?.platform;

      if (!grouped.has(platformId)) {
        grouped.set(platformId, []);
      }

      grouped.get(platformId).push(account);
    });

    return grouped;
  }, [organizationAccounts]);

  // ==========================================================
  // DISPLAY PLATFORMS
  // ==========================================================

  const accountPlatforms = useMemo(() => {
    return PLATFORM_ORDER.filter((platformId) =>
      accountsByPlatform.has(platformId),
    );
  }, [accountsByPlatform]);

  // ==========================================================
  // SYNCHRONIZE DERIVED FORM STATE
  // ==========================================================
  //
  // `social_account_ids` is the actual publishing destination.
  //
  // `platforms` is derived from the selected accounts and is
  // retained for the existing content-type/capability system.
  //
  // IMPORTANT:
  // These updates intentionally do NOT validate immediately.
  // Content-type validation should happen when the user submits
  // the form, not while they are still selecting accounts.
  // ==========================================================

  useEffect(() => {
    if (!accountsLoadedSuccessfully) {
      return;
    }

    const currentAccountIds = Array.isArray(selectedAccountIds)
      ? selectedAccountIds
      : [];
    const cleanedAccountIds = retainSelectedAccountIds({
      selectedAccountIds: currentAccountIds,
      accounts: organizationAccounts,
      capabilityMap,
    });

    const accountIdsChanged =
      cleanedAccountIds.length !== currentAccountIds.length ||
      cleanedAccountIds.some(
        (accountId, index) => accountId !== currentAccountIds[index],
      );

    if (accountIdsChanged) {
      setValue("social_account_ids", cleanedAccountIds, {
        shouldDirty: true,
        shouldValidate: false,
      });
    }

    // ----------------------------------------------------------
    // DERIVE PLATFORMS
    // ----------------------------------------------------------

    const nextPlatforms = [
      ...new Set(
        organizationAccounts
          .filter((account) => cleanedAccountIds.includes(account?.id))
          .map((account) => account?.platform)
          .filter(Boolean),
      ),
    ];

    const platformsChanged =
      nextPlatforms.length !== selectedPlatforms.length ||
      nextPlatforms.some(
        (platformId, index) => platformId !== selectedPlatforms[index],
      );

    if (platformsChanged) {
      setValue("platforms", nextPlatforms, {
        shouldDirty: true,
        shouldValidate: false,
      });
    }

    // ----------------------------------------------------------
    // REMOVE CONTENT TYPES FOR REMOVED PLATFORMS
    // ----------------------------------------------------------

    const nextContentTypes = {
      ...platformContentTypes,
    };

    Object.keys(nextContentTypes).forEach((platformId) => {
      if (!nextPlatforms.includes(platformId)) {
        delete nextContentTypes[platformId];
      }
    });

    const contentTypesChanged =
      Object.keys(nextContentTypes).length !==
        Object.keys(platformContentTypes).length ||
      Object.keys(nextContentTypes).some(
        (platformId) =>
          nextContentTypes[platformId] !== platformContentTypes[platformId],
      );

    if (contentTypesChanged) {
      setValue("platform_content_types", nextContentTypes, {
        shouldDirty: true,
        shouldValidate: false,
      });
    }
  }, [
    organizationAccounts,
    accountsLoadedSuccessfully,
    capabilityMap,
    selectedAccountIds,
    selectedPlatforms,
    platformContentTypes,
    setValue,
  ]);

  // ==========================================================
  // ACCOUNT TOGGLE
  // ==========================================================

  function toggleAccount(account) {
    if (!account?.id) {
      return;
    }

    const capability = capabilityMap.get(account.platform);

    // ----------------------------------------------------------
    // MEDIA REQUIRED
    // ----------------------------------------------------------

    const isSelected = selectedAccountIds.includes(account.id);

    if (!media.length && !isSelected) {
      return;
    }

    // ----------------------------------------------------------
    // PLATFORM MUST SUPPORT MEDIA
    // ----------------------------------------------------------

    if (!capability?.available && !isSelected) {
      return;
    }

    // ----------------------------------------------------------
    // ACCOUNT MUST BE VALID
    // ----------------------------------------------------------

    if (account?.connected === false || account?.valid === false) {
      return;
    }

    const nextAccountIds = isSelected
      ? selectedAccountIds.filter((id) => id !== account.id)
      : [...selectedAccountIds, account.id];

    // ----------------------------------------------------------
    // ACCOUNT IDS
    // ----------------------------------------------------------

    setValue("social_account_ids", nextAccountIds, {
      shouldDirty: true,
      shouldValidate: false,
    });

    // ----------------------------------------------------------
    // DERIVE PLATFORMS
    // ----------------------------------------------------------

    const nextPlatforms = [
      ...new Set(
        organizationAccounts
          .filter((accountItem) => nextAccountIds.includes(accountItem?.id))
          .map((accountItem) => accountItem?.platform)
          .filter(Boolean),
      ),
    ];

    setValue("platforms", nextPlatforms, {
      shouldDirty: true,
      shouldValidate: false,
    });

    // ----------------------------------------------------------
    // CLEAN CONTENT TYPES
    // ----------------------------------------------------------

    const nextContentTypes = {
      ...platformContentTypes,
    };

    Object.keys(nextContentTypes).forEach((platformId) => {
      if (!nextPlatforms.includes(platformId)) {
        delete nextContentTypes[platformId];
      }
    });

    setValue("platform_content_types", nextContentTypes, {
      shouldDirty: true,
      shouldValidate: false,
    });

    // ----------------------------------------------------------
    // CLEAR DOWNSTREAM VALIDATION
    // ----------------------------------------------------------
    //
    // If the user previously submitted the form and errors were
    // visible, changing the publishing accounts should not keep
    // stale content-type/platform errors on screen.
    //
    // Fresh validation will happen again on submit.
    // ----------------------------------------------------------

    clearErrors(["platforms", "social_account_ids", "platform_content_types"]);
  }

  // ==========================================================
  // ORGANIZATION NOT SELECTED
  // ==========================================================

  if (!organizationId) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <Alert
          severity="info"
          icon={<InfoOutlinedIcon />}
          sx={postAlertSx}
        >
          Select an organization to view its connected social accounts.
        </Alert>
      </SectionCard>
    );
  }

  if (accountsLoading && !accountsLoadedSuccessfully) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostLoadingState
          label="LOADING CONNECTED ACCOUNTS..."
          variant="container"
          minHeight={120}
        />
      </SectionCard>
    );
  }

  if (!accountsLoadedSuccessfully && accountsError) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostErrorState
          title="Unable to load social accounts"
          message={accountsError}
          onRetry={onRetryAccounts}
          variant="container"
        />
      </SectionCard>
    );
  }

  if (!accountsLoadedSuccessfully) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostErrorState
          title="Unable to load social accounts"
          message="Social account data was not returned."
          onRetry={onRetryAccounts}
          variant="container"
        />
      </SectionCard>
    );
  }

  // ==========================================================
  // NO CONNECTED ACCOUNTS
  // ==========================================================

  if (accountsError && !organizationAccounts.length) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostErrorState
          title="Unable to refresh social accounts"
          message={accountsError}
          onRetry={onRetryAccounts}
          variant="container"
        />
      </SectionCard>
    );
  }

  if (!organizationAccounts.length && accountsRefreshing) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostLoadingState
          label="UPDATING CONNECTED ACCOUNTS..."
          variant="container"
          minHeight={120}
        />
      </SectionCard>
    );
  }

  if (!organizationAccounts.length && !accountsError) {
    return (
      <SectionCard
        title="Publishing Accounts"
        description="Choose the accounts where this post will be published."
      >
        <PostEmptyState
          title="No connected social accounts"
          description="Connect a social account to this organization before selecting a publishing destination."
          sx={{ py: 1 }}
        />
      </SectionCard>
    );
  }

  // ==========================================================
  // UNSUPPORTED PLATFORMS
  // ==========================================================

  const unsupportedPlatforms =
    media.length > 0
      ? accountPlatforms.filter(
          (platformId) => !capabilityMap.get(platformId)?.available,
        )
      : [];

  const unsupportedPlatformMessages = unsupportedPlatforms.map((platformId) => {
    const label = PLATFORM_LABELS[platformId] || platformId;
    const reason = capabilityMap.get(platformId)?.reason;
    return reason ? `${label}: ${reason}` : label;
  });

  // ==========================================================
  // RENDER
  // ==========================================================

  return (
    <SectionCard
      title="Publishing Accounts"
      description="Choose the accounts where this post will be published."
    >
      <Stack spacing={3}>
        {accountsError && (
          <PostErrorState
            title="Unable to refresh social accounts"
            message={accountsError}
            onRetry={onRetryAccounts}
            variant="inline"
          />
        )}
        {accountsRefreshing && (
          <PostLoadingState label="UPDATING CONNECTED ACCOUNTS..." variant="inline" />
        )}

        {/* ====================================================
            MEDIA REQUIRED
        ==================================================== */}

        {!media.length && (
          <Alert
            severity="info"
            icon={<InfoOutlinedIcon />}
            sx={{ ...postAlertSx, py: 0.5 }}
          >
            Upload media to choose publishing accounts.
          </Alert>
        )}

        {/* ====================================================
            UNSUPPORTED PLATFORM
        ==================================================== */}

        {unsupportedPlatforms.length > 0 && (
          <Alert
            severity="info"
            icon={<InfoOutlinedIcon />}
            sx={{ ...postAlertSx, py: 0.5 }}
          >
            Selected media can't be published to{" "}
            {unsupportedPlatformMessages.join("; ")}.
            {unsupportedPlatforms.includes(PLATFORM_IDS.INSTAGRAM) && (
              <> Instagram Post/Carousel requires every image to meet the existing
                0.75–1.91 aspect-ratio range, and Instagram Stories require exactly
                one media item. Remove incompatible media or use one Story image.</>
            )}
          </Alert>
        )}

        {/* ====================================================
            PLATFORM GROUPS
        ==================================================== */}

        {accountPlatforms.map((platformId) => {
          const platformAccounts = accountsByPlatform.get(platformId) || [];

          const platform = platformMap.get(platformId);

          const capability = capabilityMap.get(platformId);

          const isAvailable =
            media.length > 0 && Boolean(capability?.available);

          const platformName =
            platform?.name || PLATFORM_LABELS[platformId] || platformId;

          return (
            <Box key={platformId}>
              {/* ==========================================
                    PLATFORM HEADER
                ========================================== */}

              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 2,
                  mb: 1.25,
                }}
              >
                <Typography
                  component="h3"
                  sx={{
                    fontSize: 14,
                    fontWeight: 700,
                    color: "text.primary",
                    lineHeight: 1.4,
                  }}
                >
                  {platformName}
                </Typography>

                <Typography
                  sx={{
                    flexShrink: 0,
                    fontSize: 11.5,
                    color:
                      !media.length || !isAvailable
                        ? "text.disabled"
                        : "text.secondary",
                  }}
                >
                  {platformAccounts.length}{" "}
                  {platformAccounts.length === 1 ? "account" : "accounts"}
                </Typography>
              </Box>

              {/* ==========================================
                    ACCOUNT GRID
                ========================================== */}

              <Grid container spacing={1.5}>
                {platformAccounts.map((account) => {
                  const selected = selectedAccountIds.includes(account.id);

                  const disabled =
                    (!media.length && !selected) ||
                    (!isAvailable && !(platformId === PLATFORM_IDS.INSTAGRAM && selected)) ||
                    account?.connected === false ||
                    account?.valid === false;

                  return (
                    <Grid
                      key={account.id}
                      size={{
                        xs: 12,
                        sm: 6,
                        md: 4,
                      }}
                      sx={{
                        minWidth: 0,
                        "@media (max-width: 599.95px)": {
                          "& > button .MuiTypography-root": {
                            overflow: "visible",
                            textOverflow: "clip",
                            whiteSpace: "normal",
                            overflowWrap: "anywhere",
                          },
                        },
                      }}
                    >
                      <SocialAccountCard
                        account={account}
                        selected={selected}
                        disabled={disabled}
                        statusText=""
                        plannerStyle
                        onChange={() => toggleAccount(account)}
                      />
                    </Grid>
                  );
                })}
              </Grid>
            </Box>
          );
        })}

        {/* ====================================================
            VALIDATION ERROR
        ==================================================== */}

        {errors?.social_account_ids && (
          <Typography
            sx={{
              ...TYPOGRAPHY.helperText,
              color: "error.main",
            }}
          >
            {errors.social_account_ids.message}
          </Typography>
        )}
      </Stack>
    </SectionCard>
  );
}
