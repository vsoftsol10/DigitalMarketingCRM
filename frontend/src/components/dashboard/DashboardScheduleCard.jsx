import {
  Box,
  Button,
  Card,
  CardContent,
  Stack,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";

import CalendarTodayOutlinedIcon from "@mui/icons-material/CalendarTodayOutlined";
import AddRoundedIcon from "@mui/icons-material/AddRounded";
import ArrowForwardRoundedIcon from "@mui/icons-material/ArrowForwardRounded";
import InstagramIcon from "@mui/icons-material/Instagram";
import FacebookRoundedIcon from "@mui/icons-material/FacebookRounded";
import LinkedInIcon from "@mui/icons-material/LinkedIn";
import YouTubeIcon from "@mui/icons-material/YouTube";

import { TYPOGRAPHY } from "../../theme/typography";

const PLATFORM_CONFIG = {
  INSTAGRAM: { icon: InstagramIcon, color: "#E1306C", background: "#FDF2F8" },
  FACEBOOK: { icon: FacebookRoundedIcon, color: "#1877F2", background: "#EFF6FF" },
  LINKEDIN: { icon: LinkedInIcon, color: "#0A66C2", background: "#EFF6FF" },
  YOUTUBE: { icon: YouTubeIcon, color: "#FF0000", background: "#FEF2F2" },
};

function formatScheduledTime(scheduledAt, timezone) {
  if (!scheduledAt) {
    return "";
  }

  try {
    return new Intl.DateTimeFormat("en-US", {
      hour: "numeric",
      minute: "2-digit",
      timeZone: timezone || undefined,
    }).format(new Date(scheduledAt));
  } catch {
    return new Intl.DateTimeFormat("en-US", {
      hour: "numeric",
      minute: "2-digit",
    }).format(new Date(scheduledAt));
  }
}

function getPlatformConfig(platform) {
  return PLATFORM_CONFIG[String(platform || "").toUpperCase()] || {
    icon: CalendarTodayOutlinedIcon,
    color: "#64748B",
    background: "#F1F5F9",
  };
}

export default function DashboardScheduleCard({ schedule = [], onCreatePost }) {
  const navigate = useNavigate();
  const scheduleItems = Array.isArray(schedule) ? schedule : [];

  function openCalendarTarget(targetId) {
    navigate("/calendar", {
      state: {
        targetId,
      },
    });
  }

  return (
    <Card
      elevation={0}
      sx={{
        position: "relative",
        overflow: "hidden",
        minWidth: 0,
        border: "1px solid #DDE3F1",
        borderRadius: "20px",
        height: { xs: "auto", sm: 440, lg: 450 },
        minHeight: { xs: 360, sm: 440, lg: 450 },
        background: "#FFFFFF",
        boxShadow: "0 4px 12px rgba(41,55,103,.045)",
        "&::before": {
          content: "\"\"",
          position: "absolute",
          inset: 4,
          borderRadius: "20px",
          border: "none",
          pointerEvents: "none",
        },
      }}
    >
      <CardContent
        sx={{
          position: "relative",
          zIndex: 1,
          p: { xs: 2.5, md: 3 },
          height: "100%",
          display: "flex",
          flexDirection: "column",

          "&:last-child": {
            pb: { xs: 2.5, md: 3 },
          },
        }}
      >
        {/* Header */}

        <Stack
          direction="row"
          sx={{
            width: "100%",
            alignItems: "center",
            gap: { xs: 1, sm: 0 },
            minWidth: 0,
          }}
        >
          {/* Left */}
          <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ ...TYPOGRAPHY.sectionTitle, overflowWrap: "anywhere" }}>
              Today's Schedule
            </Typography>

            <Typography
              sx={{
                mt: 0.5,
                fontSize: 15,
                color: "#64748B",
                overflowWrap: "anywhere",
              }}
            >
              {scheduleItems.length} posts planned for today
            </Typography>
          </Box>

          {/* Right */}
          <Stack
            component="button"
            type="button"
            onClick={() => navigate("/calendar")}
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{
              color: "#64748B",
              flexShrink: 0,
              borderRadius: "10px",
              background: "#FFFFFF",
              border: "1px solid #E2E8F0",
              px: { xs: 1, sm: 1.5 },
              py: 1,
              cursor: "pointer",
              boxShadow: "none",
              minHeight: { xs: 44, sm: "auto" },
              maxWidth: { xs: "42%", sm: "none" },
            }}
          >
            <CalendarTodayOutlinedIcon
              sx={{
                fontSize: 18,
                color: "#6F80A7",
              }}
            />

            <Typography
              sx={{
                fontSize: 14,
                fontWeight: 600,
                whiteSpace: "nowrap",
              }}
            >
              Calendar
            </Typography>
          </Stack>
        </Stack>

        {scheduleItems.length === 0 ? (
          <Box
          sx={{
            flex: 1,
            width: "100%",
            minWidth: 0,

            display: "flex",
            flexDirection: "column",

            justifyContent: "center",
            alignItems: "center",

            textAlign: "center",
          }}
        >
          <Box
            sx={{
              width: 58,
              height: 58,

              borderRadius: "50%",

              background: "#F1F5F9",
              border: "none",
              boxShadow: "none",

              display: "flex",
              justifyContent: "center",
              alignItems: "center",

              mb: 2.2,
            }}
          >
            <CalendarTodayOutlinedIcon
              sx={{
                fontSize: 24,
                color: "#8292AE",
                filter: "none",
              }}
            />
          </Box>

          <Typography
            sx={{
              fontSize: { xs: 16, sm: 18 },
              fontWeight: 700,
              color: "#1E293B",
              lineHeight: 1.3,
              overflowWrap: "anywhere",
            }}
          >
            Nothing scheduled today
          </Typography>

          <Typography
            sx={{
              mt: 1,
              maxWidth: 360,
              width: "100%",
              px: 1,
              overflowWrap: "anywhere",

              fontSize: 16,

              lineHeight: 1.6,

              color: "#64748B",
            }}
          >
            Your calendar is clear. Create a post to fill today's schedule.
          </Typography>

          <Button
            variant="outlined"
            startIcon={<AddRoundedIcon />}
            onClick={onCreatePost}
            sx={{
              mt: 2,
              height: { xs: 44, sm: 36 },
              maxWidth: "100%",
              whiteSpace: "normal",
              px: 2,
              borderRadius: "999px",
              color: "#4F46E5",
              borderColor: "#C7D2FE",
              bgcolor: "#FFFFFF",
              boxShadow: "none",
              "&:hover": { bgcolor: "#F8FAFF", borderColor: "#A5B4FC" },

              textTransform: "none",

              fontSize: 15,
              fontWeight: 600,
              minHeight: { xs: 44, sm: 36 },
            }}
          >
            Create Post
          </Button>
          </Box>
        ) : (
          <Box
            sx={{
              flex: 1,
              mt: 3,
              minWidth: 0,
              overflowY: { xs: "visible", sm: "auto" },
              pr: 0.5,

              "&::-webkit-scrollbar": {
                width: 4,
              },

              "&::-webkit-scrollbar-thumb": {
                background: "#CBD5E1",
                borderRadius: 20,
              },
            }}
          >
            {scheduleItems.map((item, index) => (
              <Box
                key={item.target_id}
                component="button"
                type="button"
                onClick={() => openCalendarTarget(item.target_id)}
                aria-label={`Open ${item.title || "scheduled post"} in Calendar`}
                sx={{
                  width: "100%",
                  border: 0,
                  bgcolor: "transparent",
                  m: 0,
                  p: 1.5,
                  textAlign: "left",
                  font: "inherit",
                  cursor: "pointer",
                  borderRadius: "14px",
                  borderBottom:
                    index === scheduleItems.length - 1
                      ? "none"
                      : "1px solid #E2E8F0",
                  transition: "background-color 0.2s ease, border-color 0.2s ease",
                  "&:hover": {
                    bgcolor: "#F8FAFC",
                  },
                  "&:focus-visible": {
                    outline: "2px solid #2563EB",
                    outlineOffset: "2px",
                  },
                }}
              >
                {(() => {
                  const platformConfig = getPlatformConfig(item.platform);
                  const PlatformIcon = platformConfig.icon;

                  return (
                    <Stack direction="row" spacing={1.5} alignItems="center" sx={{ minWidth: 0 }}>
                      <Box
                        sx={{
                          width: 38,
                          height: 38,
                          borderRadius: "12px",
                          bgcolor: platformConfig.background,
                          color: platformConfig.color,
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "center",
                          flexShrink: 0,
                        }}
                      >
                        <PlatformIcon sx={{ fontSize: 20 }} />
                      </Box>

                      <Box sx={{ flex: 1, minWidth: 0 }}>
                        <Stack direction="row" justifyContent="space-between" spacing={1} sx={{ minWidth: 0, flexWrap: { xs: "wrap", sm: "nowrap" } }}>
                          <Typography sx={{ fontSize: 14, fontWeight: 700, color: "#1E293B", overflowWrap: "anywhere" }}>
                            {formatScheduledTime(item.scheduled_at, item.timezone)}
                          </Typography>
                          <Typography sx={{ fontSize: 12, fontWeight: 600, color: "#64748B", textTransform: "capitalize", overflowWrap: "anywhere" }}>
                            {item.platform?.toLowerCase() || ""}
                          </Typography>
                        </Stack>
                        <Typography title={item.title || "Untitled Post"} sx={{ mt: 0.35, fontSize: 15, fontWeight: 600, color: "#1E293B", overflow: { xs: "visible", sm: "hidden" }, textOverflow: { xs: "clip", sm: "ellipsis" }, whiteSpace: { xs: "normal", sm: "nowrap" }, overflowWrap: { xs: "anywhere", sm: "normal" } }}>
                          {item.title || "Untitled Post"}
                        </Typography>
                        <Typography title={`${item.organization_name || ""}${item.social_account ? ` • ${item.social_account}` : ""}`} sx={{ mt: 0.2, fontSize: 13, color: "#64748B", overflow: { xs: "visible", sm: "hidden" }, textOverflow: { xs: "clip", sm: "ellipsis" }, whiteSpace: { xs: "normal", sm: "nowrap" }, overflowWrap: { xs: "anywhere", sm: "normal" } }}>
                          {item.organization_name}
                          {item.social_account ? ` • ${item.social_account}` : ""}
                        </Typography>
                      </Box>

                      <ArrowForwardRoundedIcon sx={{ color: "#94A3B8", fontSize: 20, flexShrink: 0 }} />
                    </Stack>
                  );
                })()}
              </Box>
            ))}
          </Box>
        )}
      </CardContent>
    </Card>
  );
}
