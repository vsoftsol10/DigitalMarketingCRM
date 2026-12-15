import { Box, Button, Typography } from "@mui/material";
import ShareOutlinedIcon from "@mui/icons-material/ShareOutlined";

// ============================================================
// SOCIAL ACCOUNT EMPTY STATE
// ============================================================
//
// Reusable empty-state component.
//
// Used when an organization has no connected social accounts.
//
// This component is UI-only.
// It does not:
// - fetch API data
// - perform OAuth
// - know organization details
// - contain platform-specific logic
//
// Parent component decides what should happen when the user
// clicks "Connect an account".
//
// ============================================================

export default function SocialAccountEmptyState({
  title = "No accounts connected yet",
  description = "Connect this organization's social accounts to start publishing and managing social activity.",
  actionLabel = "Connect an account",
  showAction = false,
  onAction,
  disabled = false,
}) {
  // ============================================================
  // ACTION
  // ============================================================

  const handleAction = () => {
    if (disabled || typeof onAction !== "function") {
      return;
    }

    onAction();
  };

  // ============================================================
  // RENDER
  // ============================================================

  return (
    <Box
      role="region"
      aria-label={title}
      sx={{
        width: "100%",
        minWidth: 0,
        boxSizing: "border-box",
        minHeight: 190,

        px: {
          xs: 2,
          sm: 3,
        },

        py: 4,

        border: "1px dashed #CBD5E1",

        borderRadius: "18px",

        bgcolor: "#FFFFFF",

        display: "flex",

        flexDirection: "column",

        alignItems: "center",

        justifyContent: "center",

        textAlign: "center",
      }}
    >
      {/* ======================================================
          ICON
      ====================================================== */}

      <Box
        aria-hidden="true"
        sx={{
          width: 50,

          height: 50,

          borderRadius: "14px",

          bgcolor: "#F1F5F9",

          display: "flex",

          alignItems: "center",

          justifyContent: "center",

          mb: 2,
        }}
      >
        <ShareOutlinedIcon
          sx={{
            fontSize: 24,

            color: "#64748B",
          }}
        />
      </Box>

      {/* ======================================================
          TITLE
      ====================================================== */}

      <Typography
        component="h3"
        sx={{
          "@media (max-width: 599.95px)": {
            maxWidth: "100%",
            overflowWrap: "anywhere",
          },
          fontSize: 16,

          fontWeight: 600,

          color: "#1E293B",

          lineHeight: 1.4,

          m: 0,
        }}
      >
        {title}
      </Typography>

      {/* ======================================================
          DESCRIPTION
      ====================================================== */}

      <Typography
        sx={{
          mt: 0.75,
          width: { xs: "100%", sm: "auto" },
          maxWidth: 540,

          fontSize: 14,

          lineHeight: 1.6,

          color: "#64748B",
          "@media (max-width: 599.95px)": { overflowWrap: "anywhere" },
        }}
      >
        {description}
      </Typography>

      {/* ======================================================
          OPTIONAL ACTION
      ====================================================== */}

      {showAction && (
        <Button
          type="button"
          variant="outlined"
          onClick={handleAction}
          disabled={disabled || typeof onAction !== "function"}
          sx={{
            mt: 2.5,

            minWidth: 150,

            height: 38,
            maxWidth: "100%",

            px: 2,

            borderRadius: "10px",

            borderColor: "#CBD5E1",

            color: "#475569",

            textTransform: "none",

            fontSize: 13,

            fontWeight: 600,
            "@media (max-width: 599.95px)": {
              minWidth: 0,
              height: "auto",
              minHeight: 44,
              whiteSpace: "normal",
              overflowWrap: "anywhere",
            },

            boxShadow: "none",

            "&:hover": {
              borderColor: "#7B61E8",

              color: "#6941D9",

              bgcolor: "#F5F2FF",

              boxShadow: "none",
            },

            "&.Mui-disabled": {
              borderColor: "#E2E8F0",

              color: "#94A3B8",
            },
          }}
        >
          {actionLabel}
        </Button>
      )}
    </Box>
  );
}
