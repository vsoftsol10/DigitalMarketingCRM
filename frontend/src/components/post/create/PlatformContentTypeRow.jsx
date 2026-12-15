import {
  Box,
  ButtonBase,
  Grid,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";

import InstagramIcon from "@mui/icons-material/Instagram";
import FacebookRoundedIcon from "@mui/icons-material/FacebookRounded";
import LinkedInIcon from "@mui/icons-material/LinkedIn";
import YouTubeIcon from "@mui/icons-material/YouTube";
import KeyboardArrowDownRoundedIcon from "@mui/icons-material/KeyboardArrowDownRounded";
import CheckBoxOutlinedIcon from "@mui/icons-material/CheckBoxOutlined";
import CheckBoxOutlineBlankOutlinedIcon from "@mui/icons-material/CheckBoxOutlineBlankOutlined";

import toast from "react-hot-toast";

import { useState } from "react";

import { PLATFORM_COLORS } from "../../../constants/platforms/platformColors";
import { TYPOGRAPHY } from "../../../theme/typography";
import { postMenuPaperSx } from "./postUiSx";

// ============================================================
// PLATFORM ICONS
// ============================================================

const PLATFORM_ICONS = {
  instagram: InstagramIcon,
  facebook: FacebookRoundedIcon,
  linkedin: LinkedInIcon,
  youtube: YouTubeIcon,
};

// ============================================================
// LABEL FORMATTER
// ============================================================

function formatLabel(value = "") {
  return value
    .replace(/_/g, " ")
    .toLowerCase()
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

// ============================================================
// COMPONENT
// ============================================================

export default function PlatformContentTypeRow({
  platform,
  contentTypes = [],
  selectedValues = [],
  onChange,
  invalidSelection = false,
  invalidReason = "",
  noAvailableType = false,
}) {
  const platformKey = platform?.icon?.toLowerCase();

  const colors = PLATFORM_COLORS[platformKey];

  const Icon = PLATFORM_ICONS[platformKey];

  const [anchorEl, setAnchorEl] = useState(null);

  const menuOpen = Boolean(anchorEl);

  const selectedOptions = contentTypes.filter((item) =>
    selectedValues.includes(item.value),
  );

  // ============================================================
  // OPEN
  // ============================================================

  function handleOpen(event) {
    setAnchorEl(event.currentTarget);
  }

  // ============================================================
  // CLOSE
  // ============================================================

  function handleClose() {
    setAnchorEl(null);
  }

  // ============================================================
  // OPTION
  // ============================================================

  function handleOptionClick(option) {
    // ----------------------------------------------------------
    // UNSUPPORTED
    // ----------------------------------------------------------

    if (!option.available) {
      toast.error(
        option.reason ||
          "This content type is not compatible with the selected media.",
      );

      return;
    }

    // ----------------------------------------------------------
    // SUPPORTED
    // ----------------------------------------------------------

    if (typeof onChange === "function") {
      onChange(option.value);
    }

    // Keep the menu open so users can select or deselect several types.
  }

  // ============================================================
  // RENDER
  // ============================================================

  return (
    <Grid container spacing={2} alignItems="flex-start">
      {/* ======================================================
          PLATFORM
      ====================================================== */}

      <Grid
        size={{
          xs: 12,
          md: 4,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            minHeight: 48,
          }}
        >
          {/* ==================================================
              PLATFORM ICON
          ================================================== */}

          <Box
            sx={{
              width: 40,
              height: 40,

              borderRadius: "11px",

              bgcolor: colors?.iconBg || "#F1F5F9",

              display: "flex",

              alignItems: "center",

              justifyContent: "center",

              flexShrink: 0,
            }}
          >
            {Icon && (
              <Icon
                sx={{
                  fontSize: 20,

                  color: colors?.iconColor || "#475569",
                }}
              />
            )}
          </Box>

          {/* ==================================================
              PLATFORM INFO
          ================================================== */}

          <Box
            sx={{
              minWidth: 0,
            }}
          >
            <Typography
              sx={{
                ...TYPOGRAPHY.inputLabel,

                fontSize: 14,

                fontWeight: 600,
              }}
            >
              {platform.name}
            </Typography>

            {/* =================================================
                NO AVAILABLE CONTENT TYPE
            ================================================= */}

            {!invalidSelection && noAvailableType && (
              <Typography
                sx={{
                  mt: 0.25,

                  fontSize: 11.5,

                  lineHeight: 1.4,

                  color: "text.secondary",
                }}
              >
                No compatible content type
              </Typography>
            )}
          </Box>
        </Box>
      </Grid>

      {/* ======================================================
          CONTENT TYPE
      ====================================================== */}

      <Grid
        size={{
          xs: 12,
          md: 8,
        }}
      >
        <ButtonBase
          type="button"
          onClick={handleOpen}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          sx={{
            width: "100%",

            minHeight: 40,

            px: 1.5,

            display: "flex",

            alignItems: "center",

            justifyContent: "space-between",

            border: "1px solid",

            borderColor: invalidSelection ? "error.main" : "#D8DEEA",

            borderRadius: "12px",

            background: "#FFFFFF",
            boxShadow: "none",

            textAlign: "left",

            transition: "border-color .2s ease, background-color .2s ease",

            "&:hover": {
              borderColor: invalidSelection ? "error.main" : "primary.main",

              bgcolor: "#F8FAFC",
            },

            "&:focus-visible": {
              outline: "2px solid",

              outlineColor: invalidSelection ? "error.main" : "primary.main",

              outlineOffset: 2,
            },
          }}
        >
          <Typography
            sx={{
              flex: "1 1 auto",
              minWidth: 0,
              pr: 1,
              fontSize: 13.5,

              color: selectedOptions.length
                ? "text.primary"
                : invalidSelection
                  ? "error.main"
                  : "text.secondary",

              fontWeight: selectedOptions.length ? 500 : 400,
              overflowWrap: "anywhere",
            }}
          >
            {selectedOptions.length
              ? selectedOptions.map((item) => formatLabel(item.value)).join(", ")
              : "Select Content Type"}
          </Typography>

          <KeyboardArrowDownRoundedIcon
            sx={{
              fontSize: 20,

              color: invalidSelection ? "error.main" : "text.secondary",
            }}
          />
        </ButtonBase>

        {/* ====================================================
            SINGLE ERROR MESSAGE
        ==================================================== */}

        {invalidSelection && (
          <Typography
            sx={{
              mt: 0.75,

              fontSize: 12,

              lineHeight: 1.5,

              color: "error.main",

              fontWeight: 500,
              overflowWrap: "anywhere",
            }}
          >
            {invalidReason}
          </Typography>
        )}

        {/* ====================================================
            MENU
        ==================================================== */}

        <Menu
          anchorEl={anchorEl}
          open={menuOpen}
          onClose={handleClose}
          anchorOrigin={{
            vertical: "bottom",
            horizontal: "left",
          }}
          transformOrigin={{
            vertical: "top",
            horizontal: "left",
          }}
          slotProps={{
            paper: {
              sx: {
                ...postMenuPaperSx,
                minWidth: { xs: "min(260px, calc(100vw - 32px))", sm: 260 },
                maxWidth: { xs: "calc(100vw - 32px)", sm: "calc(100vw - 64px)" },
                maxHeight: "min(320px, calc(100dvh - 32px))",
                overflowY: "auto",
              },
            },
          }}
        >
          {/* ==================================================
              EMPTY
          ================================================== */}

          {contentTypes.length === 0 && (
            <MenuItem disabled>
              <Typography
                sx={{
                  fontSize: 13,

                  color: "text.secondary",
                }}
              >
                No content types available
              </Typography>
            </MenuItem>
          )}

          {/* ==================================================
              OPTIONS
          ================================================== */}

          {contentTypes.map((option) => {
            const available = Boolean(option.available);

            return (
              <MenuItem
                key={option.value}
                selected={selectedValues.includes(option.value)}
                onClick={() => handleOptionClick(option)}
                aria-disabled={!available}
                sx={{
                  minHeight: 42,

                  px: 1.5,

                  borderRadius: 1,

                  mx: 0.5,

                  opacity: available ? 1 : 0.5,

                  cursor: available ? "pointer" : "not-allowed",

                  "&.Mui-selected": {
                    bgcolor: available ? "action.selected" : "transparent",
                  },

                  "&.Mui-selected:hover": {
                    bgcolor: available ? "action.hover" : "transparent",
                  },

                  "&:hover": available
                    ? {
                        bgcolor: "action.hover",
                      }
                    : {
                        bgcolor: "transparent",
                      },
                }}
              >
                <Box
                  sx={{
                    width: "100%",

                    display: "flex",

                    alignItems: "center",

                    justifyContent: "space-between",

                    gap: 2,
                  }}
                >
                  {selectedValues.includes(option.value) ? (
                    <CheckBoxOutlinedIcon
                      aria-hidden="true"
                      sx={{ fontSize: 18, color: available ? "primary.main" : "text.disabled" }}
                    />
                  ) : (
                    <CheckBoxOutlineBlankOutlinedIcon
                      aria-hidden="true"
                      sx={{ fontSize: 18, color: available ? "text.secondary" : "text.disabled" }}
                    />
                  )}
                  <Typography
                    sx={{
                      fontSize: 13.5,

                      fontWeight: available ? 500 : 400,

                      color: available ? "text.primary" : "text.secondary",
                    }}
                  >
                    {formatLabel(option.value)}
                  </Typography>

                  {!available && (
                    <Typography
                      sx={{
                        fontSize: 11,

                        color: "text.disabled",

                      whiteSpace: { xs: "normal", sm: "nowrap" },
                      overflowWrap: "anywhere",
                      }}
                    >
                      Not available
                    </Typography>
                  )}
                </Box>
              </MenuItem>
            );
          })}
        </Menu>
      </Grid>
    </Grid>
  );
}
