import { Box, Chip, Divider, Stack, Typography } from "@mui/material";

import CalendarTodayOutlinedIcon from "@mui/icons-material/CalendarTodayOutlined";

function formatPlan(value) {
  if (!value) {
    return "-";
  }

  return value.charAt(0).toUpperCase() + value.slice(1).toLowerCase();
}

function formatBillingCycle(value) {
  if (!value) {
    return "-";
  }

  return value.charAt(0).toUpperCase() + value.slice(1).toLowerCase();
}

function formatStatus(value) {
  if (!value) {
    return "-";
  }

  return value.charAt(0).toUpperCase() + value.slice(1).toLowerCase();
}

function formatDate(value) {
  if (!value) {
    return "-";
  }

  const date = new Date(value);

  if (Number.isNaN(date.getTime())) {
    return "-";
  }

  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

function getStatusStyles(status) {
  switch (status) {
    case "active":
      return {
        background: "#ECFDF3",
        color: "#059669",
        border: "#A7F3D0",
      };

    case "scheduled":
      return {
        background: "#EFF6FF",
        color: "#2563EB",
        border: "#BFDBFE",
      };

    case "expired":
      return {
        background: "#FEF2F2",
        color: "#DC2626",
        border: "#FECACA",
      };

    case "cancelled":
      return {
        background: "#F8FAFC",
        color: "#64748B",
        border: "#CBD5E1",
      };

    default:
      return {
        background: "#F8FAFC",
        color: "#64748B",
        border: "#CBD5E1",
      };
  }
}

export default function SubscriptionHistoryItem({
  subscription,
  isLast = false,
}) {
  if (!subscription) {
    return null;
  }

  const statusStyles = getStatusStyles(subscription.status);

  return (
    <Box>
      <Box
        sx={{
          p: 2,
          borderRadius: "18px",
          border: "1px solid #E5E9F1",
          background: "#FFFFFF",
          boxShadow: "0 2px 8px rgba(41,55,103,.04)",
        }}
      >
        <Stack direction="row" spacing={{ xs: 1.25, sm: 2 }} alignItems="flex-start" sx={{ minWidth: 0 }}>
        <Box
          sx={{
            width: 42,
            height: 42,

            borderRadius: "12px",

            background: "#F1F5FF",

            border: "1px solid #E1E8FA",

            boxShadow: "none",

            display: "flex",
            alignItems: "center",
            justifyContent: "center",

            flexShrink: 0,
          }}
        >
          <CalendarTodayOutlinedIcon
            sx={{
              fontSize: 19,
              color: "#4E67D8",
            }}
          />
        </Box>

        <Box
          sx={{
            flex: 1,
            minWidth: 0,
          }}
        >
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            justifyContent="space-between"
            sx={{ minWidth: 0, gap: 1, flexWrap: { xs: "wrap", sm: "nowrap" } }}
          >
            <Typography
              sx={{
                fontSize: 16,
                lineHeight: "22px",
                fontWeight: 700,
                color: "#0F172A",
                minWidth: 0,
                flex: "1 1 auto",
                overflowWrap: "anywhere",
              }}
            >
              {formatPlan(subscription.plan_name)}
            </Typography>

            <Chip
              size="small"
              label={formatStatus(subscription.status)}
              sx={{
                height: 26,
                flexShrink: 0,

                borderRadius: "999px",

                backgroundColor: statusStyles.background,

                color: statusStyles.color,

                border: "1px solid",

                borderColor: statusStyles.border,

                fontSize: 12,
                fontWeight: 600,
              }}
            />
          </Stack>

          <Typography
            sx={{
              mt: 0.35,

              fontSize: 13,
              color: "#657899",
              overflowWrap: "anywhere",
            }}
          >
            {formatBillingCycle(subscription.billing_cycle)}
          </Typography>

          <Stack
            direction={{
              xs: "column",
              sm: "row",
            }}
            spacing={{
              xs: 0.75,
              sm: 2,
            }}
            sx={{
              mt: 1.5,
            }}
          >
            <Typography
              sx={{
                fontSize: 13,
                color: "#657899",
              }}
            >
              {formatDate(subscription.start_date)}
            </Typography>

            <Typography
              sx={{
                fontSize: 13,
                color: "#8294B4",
              }}
            >
              →
            </Typography>

            <Typography
              sx={{
                fontSize: 13,
                color: "#64748B",
              overflowWrap: "anywhere",
              }}
            >
              {formatDate(subscription.expiry_date)}
            </Typography>
          </Stack>
        </Box>
        </Stack>
      </Box>

      {!isLast && (
        <Divider
          sx={{
            my: 2.5,
            borderColor: "rgba(146,168,201,.24)",
          }}
        />
      )}
    </Box>
  );
}
