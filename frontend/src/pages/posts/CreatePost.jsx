import { FormProvider, useForm, useWatch } from "react-hook-form";

import { zodResolver } from "@hookform/resolvers/zod";

import toast from "react-hot-toast";

import { Box, Grid } from "@mui/material";

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { useQuery } from "@tanstack/react-query";

import postService from "../../services/post.service";
import postMediaUploadService from "../../services/postMediaUpload.service";
import organizationService from "../../services/organization/organization.service";
import socialAccountService from "../../services/social/socialAccount.service";

import OrganizationSection from "../../components/post/create/OrganizationSection";
import PlatformSection from "../../components/post/create/PlatformSection";
import ContentTypeSection from "../../components/post/create/ContentTypeSection";
import MediaUploadSection from "../../components/post/create/media/MediaUploadSection";
import AICaptionSection from "../../components/post/create/AICaptionSection";
import ImageCaptionAssistantDialog from "../../components/post/create/ai/ImageCaptionAssistantDialog";
import CaptionSection from "../../components/post/create/CaptionSection";

import LivePreviewSection from "../../components/post/create/LivePreviewSection";
import PublishingSection from "../../components/post/create/PublishingSection";

import { createPostDefaultValues } from "../../constants/forms/createPostDefaultValues";

import { createPostSchema } from "../../validation/createPost.schema";

import { buildCreatePostPayload } from "../../utils/post/createPostPayload";
import { isMediaReadyForPost } from "../../utils/post/mediaUploadState";
import { getPlatformStates } from "../../utils/post/platformCapability.utils";

import { CREATE_POST } from "../../data/post";
import PostLoadingState from "../../components/post/create/PostLoadingState";
import PostErrorState from "../../components/post/create/PostErrorState";
import CreatePostHeader from "../../components/post/create/CreatePostHeader";
import OrganizationRequiredEmptyState from "../../components/organization/OrganizationRequiredEmptyState";

export default function CreatePost() {
  const location = useLocation();
  const navigate = useNavigate();
  const plannerPrefill = location.state?.plannerPrefill;
  const hasAppliedPlannerBasePrefill = useRef(false);
  const hasAppliedPlannerAccountsPrefill = useRef(false);
  const createIdempotencyKeyRef = useRef("");
  const clearMediaRef = useRef(null);
  // ============================================================
  // FORM
  // ============================================================

  const methods = useForm({
    defaultValues: createPostDefaultValues,

    resolver: zodResolver(createPostSchema),

    mode: "onSubmit",

    reValidateMode: "onChange",

    shouldFocusError: true,
  });

  const {
    handleSubmit,
    reset,

    setValue,

    formState: { isSubmitting: formIsSubmitting },
  } = methods;

  const registerClearMedia = useCallback((clearMedia) => {
    clearMediaRef.current = clearMedia;
  }, []);

  const handleUseImageCaption = useCallback((caption) => {
    setValue("caption", caption, {
      shouldDirty: true,
      shouldValidate: true,
    });
  }, [setValue]);

  // ============================================================
  // PAGE DATA
  // ============================================================

  const selectedOrganizationId = useWatch({
    control: methods.control,
    name: "organization",
  }) || "";

  const media = useWatch({
    control: methods.control,
    name: "media",
  }) || [];

  const {
    data: organizationsResponse,
    isFetching: isFetchingOrganizations,
    error: organizationsError,
    refetch: refetchOrganizations,
  } = useQuery({
    queryKey: ["organization-options", "create-post"],
    queryFn: () => organizationService.getOrganizationOptions(),
  });

  const {
    data: socialAccountsResponse,
    isLoading: isLoadingSocialAccounts,
    isFetching: isFetchingSocialAccounts,
    error: socialAccountsError,
    refetch: refetchSocialAccounts,
  } = useQuery({
    queryKey: ["organization-social-accounts", selectedOrganizationId],
    queryFn: ({ signal }) =>
      socialAccountService.getOrganizationSocialAccounts(selectedOrganizationId, {
        signal,
      }),
    enabled: Boolean(selectedOrganizationId),
  });

  const {
    data: mediaUploadPolicy,
    isLoading: isLoadingMediaUploadPolicy,
    isFetching: isFetchingMediaUploadPolicy,
    error: mediaUploadPolicyError,
    refetch: refetchMediaUploadPolicy,
  } = useQuery({
    queryKey: ["media-upload-policy"],
    queryFn: () => postMediaUploadService.getUploadPolicy(),
  });

  const createPostData = CREATE_POST;

  const hasValidOrganizationsResponse = Boolean(
    organizationsResponse?.success && Array.isArray(organizationsResponse?.data?.items),
  );
  const organizationLoadError = organizationsError || (
    organizationsResponse && !hasValidOrganizationsResponse
      ? new Error(organizationsResponse?.message || "Organization data was not returned.")
      : null
  );
  const organizations = hasValidOrganizationsResponse
    ? organizationsResponse.data.items.map((organization) => ({
        id: organization.organization_id,
        name: organization.name,
      }))
    : [];

  const socialAccountsLoadedSuccessfully = Boolean(
    Array.isArray(socialAccountsResponse?.data)
      && socialAccountsResponse?.success === true,
  );
  const socialAccountsLoadError = socialAccountsError || (
    socialAccountsResponse?.success === false
      ? new Error(socialAccountsResponse?.message || "Unable to load social accounts.")
      : null
  );
  const socialAccounts = Array.isArray(socialAccountsResponse?.data)
    ? socialAccountsResponse.data.map((account) => ({
        ...account,
        organizationId: selectedOrganizationId,
        platform: String(account.platform || "").toUpperCase(),
        accountName: account.pageName,
      }))
    : [];

  // ============================================================
  // CONTENT PLANNER PREFILL
  // ============================================================
  //
  // Planner only supplies draft form values. The existing Create Post form,
  // account loader, media rules, validation, and submit flow remain the
  // source of truth.

  useEffect(() => {
    if (
      hasAppliedPlannerBasePrefill.current ||
      !plannerPrefill ||
      !organizationsResponse?.success ||
      !organizations.some(
        (organization) => organization.id === plannerPrefill.organization,
      )
    ) {
      return;
    }

    setValue("organization", plannerPrefill.organization, {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("caption", plannerPrefill.caption || "", {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("publish_type", "SCHEDULE", {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("publish_date", plannerPrefill.publishDate || "", {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("publish_time", plannerPrefill.publishTime || "", {
      shouldDirty: false,
      shouldValidate: false,
    });
    hasAppliedPlannerBasePrefill.current = true;
  }, [organizations, organizationsResponse?.success, plannerPrefill, setValue]);

  useEffect(() => {
    if (
      hasAppliedPlannerAccountsPrefill.current ||
      !plannerPrefill ||
      selectedOrganizationId !== plannerPrefill.organization ||
      !Array.isArray(socialAccountsResponse?.data) ||
      !media.length
    ) {
      return;
    }

    const capabilityByPlatform = new Map(
      getPlatformStates({ media }).map((state) => [state.platform, state]),
    );
    const requestedAccountIds = Array.isArray(plannerPrefill.socialAccountIds)
      ? plannerPrefill.socialAccountIds
      : [];
    const availableAccounts = socialAccounts.filter(
      (account) => {
        const capability = capabilityByPlatform.get(account.platform);
        return (
          account.connected !== false &&
          account.valid !== false &&
          capability?.available
        );
      },
    );
    const selectedAccounts = availableAccounts.filter((account) =>
      requestedAccountIds.includes(account.id),
    );
    const selectedAccountIds = selectedAccounts.map((account) => account.id);
    const platforms = [...new Set(selectedAccounts.map((account) => account.platform))];
    const platformContentTypes = Object.fromEntries(
      platforms
        .filter((platform) =>
          capabilityByPlatform
            .get(platform)
            ?.contentTypes.some(
              (option) =>
                option.value === plannerPrefill.contentType && option.available,
            ),
        )
        .map((platform) => [platform, [plannerPrefill.contentType]]),
    );

    setValue("social_account_ids", selectedAccountIds, {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("platforms", platforms, {
      shouldDirty: false,
      shouldValidate: false,
    });
    setValue("platform_content_types", platformContentTypes, {
      shouldDirty: false,
      shouldValidate: false,
    });
    hasAppliedPlannerAccountsPrefill.current = true;
  }, [
    media,
    plannerPrefill,
    selectedOrganizationId,
    setValue,
    socialAccounts,
    socialAccountsResponse?.data,
  ]);

  // ============================================================
  // SUBMIT STATE
  // ============================================================

  const [isSubmitting, setIsSubmitting] = useState(false);

  // ============================================================
  // SECTION REFS
  // ============================================================

  const sectionRefs = {
    organization: useRef(null),
    media: useRef(null),
    platforms: useRef(null),
    contentType: useRef(null),
    caption: useRef(null),
    publishing: useRef(null),
  };

  // ============================================================
  // CLEAR ORGANIZATION-SCOPED SELECTIONS
  // ============================================================

  useEffect(() => {
    setValue("social_account_ids", [], { shouldValidate: false });
    setValue("platforms", [], { shouldValidate: false });
    setValue("platform_content_types", {}, { shouldValidate: false });
  }, [selectedOrganizationId, setValue]);

  // ============================================================
  // CREATE POST
  // ============================================================

  async function handleCreatePost(data) {
    /*
     * React Hook Form + Zod have already
     * validated the form before this handler.
     */

    if (isSubmitting) {
      return;
    }

    if (!isMediaReadyForPost(data.media || [])) {
      toast.error("Wait for all media uploads to finish before saving the post.");
      return;
    }

    const mediaFromOtherOrganization = (data.media || []).some(
      (item) => item.uploadOrganizationId !== data.organization,
    );
    if (mediaFromOtherOrganization) {
      toast.error("Wait for media to finish uploading for the selected organization.");
      return;
    }

    try {
      setIsSubmitting(true);

      // ========================================================
      // BUILD PAYLOAD
      // ========================================================

      const payload = buildCreatePostPayload(data, socialAccounts);

      if (!createIdempotencyKeyRef.current) {
        createIdempotencyKeyRef.current = crypto.randomUUID();
      }
      const response = await postService.createPost(
        data.organization,
        payload,
        { idempotencyKey: createIdempotencyKeyRef.current },
      );

      if (!response?.success) {
        throw new Error(response?.message || "Unable to create the post.");
      }

      if (data.publish_type === "NOW") {
        toast.success(response.message || "Post created successfully.");
      }

      if (data.publish_type === "SCHEDULE") {
        toast.success(response.message || "Post scheduled successfully.");
      }

      if (data.publish_type === "DRAFT") {
        toast.success(response.message || "Draft saved successfully.");
      }

      clearMediaRef.current?.();
      reset({
        ...createPostDefaultValues,
        organization: data.organization,
      });
      createIdempotencyKeyRef.current = "";
    } catch (error) {
      console.error("Create post failed:", error);

      const message =
        error?.response?.data?.message ||
        error?.message ||
        "Unable to create the post.";

      toast.error(message);
    } finally {
      setIsSubmitting(false);
    }
  }

  // ============================================================
  // VALIDATION ERROR
  // ============================================================

  function handleValidationError(validationErrors) {
    console.error("Create Post Validation Errors:", validationErrors);

    toast.error("Please fix the highlighted fields before publishing.");

    // ----------------------------------------------------------
    // VALIDATION PRIORITY
    // ----------------------------------------------------------

    const errorOrder = [
      {
        key: "organization",
        ref: sectionRefs.organization,
      },

      {
        key: "media",
        ref: sectionRefs.media,
      },

      {
        key: "platforms",
        ref: sectionRefs.platforms,
      },

      {
        key: "social_account_ids",
        ref: sectionRefs.platforms,
      },

      {
        key: "platform_content_types",
        ref: sectionRefs.contentType,
      },

      {
        key: "caption",
        ref: sectionRefs.caption,
      },

      {
        key: "publish_date",
        ref: sectionRefs.publishing,
      },

      {
        key: "publish_time",
        ref: sectionRefs.publishing,
      },

      {
        key: "timezone",
        ref: sectionRefs.publishing,
      },
    ];

    const firstInvalidSection = errorOrder.find(({ key }) =>
      Boolean(validationErrors?.[key]),
    );

    if (!firstInvalidSection) {
      return;
    }

    // ----------------------------------------------------------
    // SCROLL TO FIRST INVALID SECTION
    // ----------------------------------------------------------

    window.setTimeout(() => {
      firstInvalidSection.ref.current?.scrollIntoView({
        behavior: "smooth",
        block: "center",
      });
    }, 50);
  }

  // ============================================================
  // LOADING
  // ============================================================

  const hasUploadPolicy = Boolean(mediaUploadPolicy);
  const uploadPolicyLoadError = mediaUploadPolicyError || (
    !hasUploadPolicy && !isLoadingMediaUploadPolicy
      ? new Error("Media upload policy was not returned.")
      : null
  );

  if (isFetchingOrganizations) {
    return <PostLoadingState page="Create Post" />;
  }

  if (organizationLoadError && !hasValidOrganizationsResponse) {
    return (
      <PostErrorState
        title="Unable to load organizations"
        message={organizationLoadError}
        onRetry={isFetchingOrganizations ? undefined : refetchOrganizations}
        variant="page"
      />
    );
  }

  if (!hasValidOrganizationsResponse) {
    return (
      <PostErrorState
        title="Unable to load organizations"
        message="Organization data was not returned."
        onRetry={isFetchingOrganizations ? undefined : refetchOrganizations}
        variant="page"
      />
    );
  }

  if (organizations.length === 0) {
    if (organizationLoadError) {
      return (
        <PostErrorState
          title="Unable to load Create Post"
          message={organizationLoadError}
          onRetry={isFetchingOrganizations ? undefined : refetchOrganizations}
          variant="page"
        />
      );
    }

    return <OrganizationRequiredEmptyState onAction={() => navigate("/organizations/new")} />;
  }

  if (uploadPolicyLoadError && !hasUploadPolicy) {
    return (
      <PostErrorState
        title="Unable to load upload settings"
        message={uploadPolicyLoadError}
        onRetry={isFetchingMediaUploadPolicy ? undefined : refetchMediaUploadPolicy}
        variant="page"
      />
    );
  }

  if (isLoadingMediaUploadPolicy && !hasUploadPolicy) {
    return <PostLoadingState page="Create Post" />;
  }

  // ============================================================
  // RENDER
  // ============================================================

  return (
    <FormProvider {...methods}>
      <Box
        component="form"
        noValidate
        onSubmit={handleSubmit(handleCreatePost, handleValidationError)}
      >
        {organizationLoadError && hasValidOrganizationsResponse && (
          <PostErrorState
            message={organizationLoadError}
            onRetry={isFetchingOrganizations ? undefined : refetchOrganizations}
            variant="inline"
          />
        )}
        {uploadPolicyLoadError && hasUploadPolicy && (
          <PostErrorState
            title="Unable to refresh upload settings"
            message={uploadPolicyLoadError}
            onRetry={isFetchingMediaUploadPolicy ? undefined : refetchMediaUploadPolicy}
            variant="inline"
          />
        )}
        {isFetchingOrganizations && hasValidOrganizationsResponse && !organizationLoadError && (
          <PostLoadingState label="UPDATING ORGANIZATIONS..." variant="inline" />
        )}
        {isFetchingMediaUploadPolicy && hasUploadPolicy && !uploadPolicyLoadError && (
          <PostLoadingState label="UPDATING UPLOAD SETTINGS..." variant="inline" />
        )}
        <CreatePostHeader showBack={false} />
        <Grid container spacing={{ xs: 2.5, md: 3 }} alignItems="flex-start">
          {/* ==================================================
              LEFT
          ================================================== */}

          <Grid
            size={{
              xs: 12,
              lg: 8,
            }}
            sx={{ minWidth: 0 }}
          >
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                gap: { xs: 2.5, md: 3 },
              }}
            >
              {/* ==============================================
                  ORGANIZATION
              ============================================== */}

              <Box ref={sectionRefs.organization}>
                <OrganizationSection
                  organizations={organizations}
                />
              </Box>

              {/* ==============================================
                  MEDIA
              ============================================== */}

              <Box ref={sectionRefs.media}>
                <MediaUploadSection
                  config={createPostData.media}
                  organizationId={selectedOrganizationId}
                  uploadPolicy={mediaUploadPolicy}
                  onClearMediaReady={registerClearMedia}
                />
              </Box>

              {/* ==============================================
                  PUBLISHING ACCOUNTS
              ============================================== */}

              <Box ref={sectionRefs.platforms}>
                <PlatformSection
                  platforms={createPostData.platforms}
                  accounts={socialAccounts}
                  accountsLoading={isLoadingSocialAccounts}
                  accountsRefreshing={isFetchingSocialAccounts && socialAccountsLoadedSuccessfully}
                  accountsError={socialAccountsLoadError}
                  accountsLoadedSuccessfully={socialAccountsLoadedSuccessfully}
                  onRetryAccounts={isFetchingSocialAccounts ? undefined : refetchSocialAccounts}
                />
              </Box>

              {/* ==============================================
                  CONTENT TYPE
              ============================================== */}

              <Box ref={sectionRefs.contentType}>
                <ContentTypeSection platforms={createPostData.platforms} />
              </Box>

              {/* ==============================================
                  AI CAPTION
              ============================================== */}

              {/* <AICaptionSection />   */}

              {/* ==============================================
                  CAPTION
              ============================================== */}

              <Box ref={sectionRefs.caption}>
                <CaptionSection
                  assistantEntry={(
                    <ImageCaptionAssistantDialog onUseCaption={handleUseImageCaption} />
                  )}
                />
              </Box>
            </Box>
          </Grid>

          {/* ==================================================
              RIGHT
          ================================================== */}

          <Grid
            size={{
              xs: 12,
              lg: 4,
            }}
            sx={{ minWidth: 0 }}
          >
            <Box
              sx={{
                position: {
                  lg: "sticky",
                },

                top: 24,

                display: "flex",

                flexDirection: "column",

                gap: 2.5,
              }}
            >
              {/* ==============================================
                  LIVE PREVIEW
              ============================================== */}

              <LivePreviewSection
                organizations={organizations}
                platforms={createPostData.platforms}
                accounts={socialAccounts}
              />

              {/* ==============================================
                  PUBLISHING
              ============================================== */}

              <Box ref={sectionRefs.publishing}>
                <PublishingSection loading={isSubmitting || formIsSubmitting} />
              </Box>
            </Box>
          </Grid>
        </Grid>
      </Box>
    </FormProvider>
  );
}
