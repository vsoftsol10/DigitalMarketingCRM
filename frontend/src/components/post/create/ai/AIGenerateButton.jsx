import { AutoAwesomeRounded, RefreshRounded } from "@mui/icons-material";

import { Alert, Box } from "@mui/material";

import { useFormContext } from "react-hook-form";

import PrimaryButton from "../../../ui/button/PrimaryButton";

import { useGenerateAICaption } from "../../../../hooks/mutations/useGenerateAICaption";
import formatApiErrorMessage from "../../../../utils/apiErrorMessage";
import { postAlertSx, postPrimaryButtonSx } from "../postUiSx";

export default function AIGenerateButton({
  setSuggestions,
  hasSuggestion = false,
}) {
  const { watch } = useFormContext();

  const { mutate, isPending, error } = useGenerateAICaption();

  function handleGenerate() {
    const payload = {
      prompt: watch("ai_prompt"),
      tone: watch("ai_tone"),
      length: watch("ai_length"),
      include_emoji: watch("ai_include_emoji"),
      include_hashtags: watch("ai_include_hashtags"),
      include_cta: watch("ai_include_cta"),
    };

    mutate(payload, {
      onSuccess: (response) => {
        let results = [];

        if (Array.isArray(response)) {
          results = response;
        } else if (Array.isArray(response?.data)) {
          results = response.data;
        } else if (Array.isArray(response?.suggestions)) {
          results = response.suggestions;
        } else if (Array.isArray(response?.data?.suggestions)) {
          results = response.data.suggestions;
        }

        // Only one AI caption should be displayed.
        setSuggestions(results.slice(0, 1));
      },
    });
  }

  return (
    <Box sx={{ width: { xs: "100%", sm: "auto" }, flexShrink: 0 }}>
      {error && (
        <Alert severity="error" sx={{ ...postAlertSx, mb: 1.5 }}>
          {formatApiErrorMessage(error, {
            fallback: "Unable to generate captions. Please try again.",
          })}
        </Alert>
      )}
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          mt: 0.25,
          px: 1,
          py: 0.75,
          border: "1px solid #E1E6EF",
          borderRadius: "12px",
          backgroundColor: "#FFFFFF",
        }}
      >
        <PrimaryButton
          type="button"
          fullWidth={false}
          startIcon={hasSuggestion ? <RefreshRounded /> : <AutoAwesomeRounded />}
          loading={isPending}
          onClick={handleGenerate}
          sx={{
            ...postPrimaryButtonSx,
            width: "auto",
            minWidth: 0,
            minHeight: 38,
            px: 1.75,
            fontSize: 13,
          }}
        >
          {isPending
            ? "Generating..."
            : hasSuggestion
              ? "Regenerate"
              : "Generate Caption"}
        </PrimaryButton>
      </Box>
    </Box>
  );
}
