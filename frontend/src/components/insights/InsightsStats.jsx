import { Grid } from "@mui/material";
import InsightStatCard from "./InsightStatCard";

const ITEMS = [
  { key: "reach", title: "Total Reach" },
  { key: "engagement", title: "Total Engagement" },
  { key: "followers", title: "Total Followers" },
  { key: "views", title: "Total Views" },
];

export default function InsightsStats({ metrics = {}, loading = false, selected = false }) {
  return (
    <Grid container spacing={{ xs: 1.5, sm: 1.75 }} sx={{ width: "100%", minWidth: 0 }}>
      {ITEMS.map((item) => (
        <Grid key={item.key} sx={{ minWidth: 0 }} size={{ xs: 6, sm: 6, lg: 3 }}>
          <InsightStatCard
            metricKey={item.key}
            title={item.title}
            metric={metrics[item.key]}
            loading={loading}
            selected={selected}
          />
        </Grid>
      ))}
    </Grid>
  );
}
