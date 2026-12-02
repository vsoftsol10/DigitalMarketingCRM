import { useState } from "react";
import dayjs from "dayjs";
import {
  Box,
  Button,
  Card,
  CardContent,
  Alert,
  FormControl,
  MenuItem,
  Select,
  Skeleton,
  Typography,
} from "@mui/material";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import formatCompactNumber from "../../utils/formatters/formatCompactNumber";
import formatApiErrorMessage from "../../utils/apiErrorMessage";
import {
  insightsAlertSx,
  insightsGlassControlSx,
  insightsGlassSurfaceSx,
  insightsMenuPaperSx,
  insightsSecondaryButtonSx,
} from "./insightsGlassSx";

const METRICS_BY_PLATFORM = {
  instagram: [
    { key: "reach", label: "Reach" },
    { key: "engagement", label: "Engagement" },
    { key: "likes_reactions", label: "Likes / Reactions" },
    { key: "comments", label: "Comments" },
    { key: "shares", label: "Shares" },
  ],
  facebook: [
    { key: "reach", label: "Reach" },
    { key: "views", label: "Views" },
    { key: "likes_reactions", label: "Reactions" },
    { key: "comments", label: "Comments" },
    { key: "clicks", label: "Clicks" },
  ],
};

function formatSnapshotRange(since, until) {
  if (!since || !until) return "";
  const start = dayjs(since);
  const end = dayjs(until);
  if (!start.isValid() || !end.isValid()) return "";
  const startLabel = start.format("MMM D, YYYY");
  const endLabel = end.format("MMM D, YYYY");
  return startLabel === endLabel ? startLabel : `${startLabel} – ${endLabel}`;
}

const TOOLTIP_METRICS_BY_PLATFORM = {
  instagram: [
    { key: "reach", label: "Reach" },
    { key: "engagement", label: "Engagement" },
    { key: "likes_reactions", label: "Likes / Reactions" },
    { key: "comments", label: "Comments" },
    { key: "shares", label: "Shares" },
  ],
  facebook: [
    { key: "reach", label: "Reach" },
    { key: "views", label: "Views" },
    { key: "likes_reactions", label: "Reactions" },
    { key: "comments", label: "Comments" },
    { key: "clicks", label: "Clicks" },
  ],
};

function DailyMetricTooltip({ active, payload, metricKey, platform }) {
  const point = payload?.[0]?.payload;
  if (!active || !point) return null;
  const normalizedPlatform = String(platform).toLowerCase();
  const tooltipMetrics = TOOLTIP_METRICS_BY_PLATFORM[normalizedPlatform]
    || TOOLTIP_METRICS_BY_PLATFORM.instagram;

  return (
    <Box sx={{ minWidth: 210, px: 1.75, py: 1.35, ...insightsGlassSurfaceSx, borderRadius: "12px", boxShadow: "0 10px 24px rgba(31,41,80,.14)" }}>
      <Typography sx={{ color: "#26354B", fontSize: 12.5, fontWeight: 700, mb: 0.8 }}>
        {dayjs(point.date).format("dddd, MMM D")}
      </Typography>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.35 }}>
        <TooltipMetricRow label="Post Published" value={point.posts} />
        {tooltipMetrics.map((metric) => (
          <TooltipMetricRow
            key={metric.key}
            label={metric.label}
            value={point.metrics?.[metric.key]}
            selected={metricKey === metric.key}
          />
        ))}
      </Box>
    </Box>
  );
}

function TooltipMetricRow({ label, value, selected = false }) {
  return (
    <Box sx={{ display: "flex", justifyContent: "space-between", gap: 2 }}>
      <Typography sx={{ color: "#8292AA", fontSize: 12, whiteSpace: "nowrap" }}>{label}</Typography>
      <Typography sx={{ color: selected && value != null ? "#6941D9" : "#4B5563", fontSize: 12, fontWeight: selected ? 700 : 600, textAlign: "right" }}>
        {value == null ? "Unavailable" : formatCompactNumber(value)}
        </Typography>
    </Box>
  );
}

function ChartMessage({ children, action }) {
  return (
    <Box sx={{ height: { xs: 260, sm: 320 }, display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center", px: 2 }}>
      <Box sx={{ px: 3, py: 2, border: "1px solid #E5E9F1", borderRadius: "12px", background: "#F8FAFC", boxShadow: "none" }}>
        <Typography sx={{ color: "#52647C", fontSize: 14, fontWeight: 600 }}>{children}</Typography>
        {action}
      </Box>
    </Box>
  );
}

export default function PostPerformanceCard({
  platform,
  since,
  until,
  selected,
  postPerformance,
  loading,
  error,
  onRetry,
}) {
  const normalizedPlatform = String(platform).toLowerCase();
  const metrics = METRICS_BY_PLATFORM[normalizedPlatform] || METRICS_BY_PLATFORM.instagram;
  const [metricSelection, setMetricSelection] = useState({
    platform: normalizedPlatform,
    metricKey: "reach",
  });
  const selectionIsSupported = metrics.some((metric) => metric.key === metricSelection.metricKey);
  const activeMetricKey = selectionIsSupported ? metricSelection.metricKey : "reach";
  if (metricSelection.platform !== normalizedPlatform) {
    setMetricSelection({
      platform: normalizedPlatform,
      metricKey: selectionIsSupported ? metricSelection.metricKey : "reach",
    });
  }
  const selectedMetric = metrics.find((metric) => metric.key === activeMetricKey) || metrics[0];
  const snapshotSince = postPerformance?.since || since;
  const snapshotUntil = postPerformance?.until || until;
  const snapshotRange = formatSnapshotRange(snapshotSince, snapshotUntil);
  const dailyMetrics = Array.isArray(postPerformance?.data) ? postPerformance.data : [];
  const chartData = dailyMetrics.map((point) => ({
    ...point,
    value: point.metrics?.[activeMetricKey],
  }));
  const hasPosts = chartData.some((point) => point.posts > 0);
  const hasAvailableMetric = chartData.some((point) => point.posts > 0 && typeof point.value === "number");

  return (
    <Card elevation={0} sx={{ width: "100%", minWidth: 0, ...insightsGlassSurfaceSx, borderRadius: "20px" }}>
      <CardContent sx={{ p: { xs: 2, sm: 2.5, lg: 3 }, "&:last-child": { pb: { xs: 2, sm: 2.5, lg: 3 } } }}>
        <Box sx={{ display: "flex", justifyContent: "space-between", alignItems: { xs: "flex-start", sm: "center" }, flexDirection: { xs: "column", sm: "row" }, gap: 1.5, mb: 1.5 }}>
          <Box sx={{ minWidth: 0 }}>
            <Typography sx={{ color: "#1D3157", fontSize: 20, lineHeight: 1.3, fontWeight: 750 }}>Post Performance</Typography>
            <Typography sx={{ mt: 0.5, color: "#687E9F", fontSize: 14 }}>
              Daily performance of posts published{snapshotRange ? ` during ${snapshotRange}` : " during the saved snapshot period"}.
            </Typography>
          </Box>
          <FormControl size="small" sx={{ width: { xs: "100%", sm: 180 }, flexShrink: 0 }}>
            <Select
              value={activeMetricKey}
              onChange={(event) => setMetricSelection({
                platform: normalizedPlatform,
                metricKey: event.target.value,
              })}
              inputProps={{ "aria-label": "Post performance metric" }}
              MenuProps={{ PaperProps: { sx: insightsMenuPaperSx } }}
              sx={{ height: 42, ...insightsGlassControlSx, borderRadius: "12px", color: "#334155", fontSize: 14, "& .MuiOutlinedInput-notchedOutline": { borderColor: "transparent" }, "&:hover .MuiOutlinedInput-notchedOutline": { borderColor: "#B8C3D8" }, "&.Mui-focused .MuiOutlinedInput-notchedOutline": { borderColor: "#7B61E8", borderWidth: 1 } }}
            >
              {metrics.map((metric) => <MenuItem key={metric.key} value={metric.key}>{metric.label}</MenuItem>)}
            </Select>
          </FormControl>
        </Box>

        {error && postPerformance && (
          <Alert
            severity="error"
            action={(
              <Button size="small" color="inherit" onClick={onRetry}>
                Retry
              </Button>
            )}
            sx={{ ...insightsAlertSx, mb: 1.5 }}
          >
            Could not refresh post performance. Previously loaded chart data remains visible. {formatApiErrorMessage(error, { fallback: "Please try again." })}
          </Alert>
        )}

        {loading ? (
          <Box sx={{ height: { xs: 260, sm: 320 } }}>
            <Skeleton variant="rounded" width="100%" height="100%" sx={{ borderRadius: 3 }} />
          </Box>
        ) : error && !postPerformance ? (
          <ChartMessage action={(
            <Button size="small" onClick={onRetry} sx={{ ...insightsSecondaryButtonSx, mt: 1 }}>
              Retry chart data
            </Button>
          )}>
            {formatApiErrorMessage(error, { fallback: "Could not load post performance data for this period." })}
          </ChartMessage>
        ) : !selected ? (
          <ChartMessage>Select an account to view post performance.</ChartMessage>
        ) : !hasPosts ? (
          <ChartMessage>No posts were found in this published snapshot.</ChartMessage>
        ) : !hasAvailableMetric ? (
          <ChartMessage>{selectedMetric.label} data is unavailable for the posts in this published snapshot.</ChartMessage>
        ) : (
          <Box sx={{ width: "100%", height: { xs: 260, sm: 320 }, minWidth: 0, p: { xs: 0.5, sm: 1 }, border: "1px solid #E5E9F1", borderRadius: "14px", background: "#FFFFFF", boxShadow: "none" }}>
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={chartData} margin={{ top: 20, right: 14, left: -12, bottom: 8 }}>
                <defs>
                  <linearGradient id="post-performance-fill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#7650DF" stopOpacity={0.2} />
                    <stop offset="100%" stopColor="#7650DF" stopOpacity={0.02} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="#D9E5F5" strokeDasharray="3 4" vertical />
                <XAxis dataKey="label" axisLine={false} tickLine={false} tick={{ fontSize: 10, fill: "#7387A6" }} minTickGap={22} />
                <YAxis axisLine={false} tickLine={false} tick={{ fontSize: 10, fill: "#7387A6" }} tickFormatter={formatCompactNumber} width={48} allowDecimals={false} />
                <Tooltip filterNull={false} content={<DailyMetricTooltip metricKey={activeMetricKey} platform={platform} />} />
                <Area
                  type="linear"
                  dataKey="value"
                  name={selectedMetric.label}
                  stroke="#7650DF"
                  strokeWidth={3}
                  fill="url(#post-performance-fill)"
                  connectNulls={false}
                  activeDot={{ r: 4, fill: "#7650DF", stroke: "#fff", strokeWidth: 2 }}
                  dot={false}
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </Box>
        )}
      </CardContent>
    </Card>
  );
}
