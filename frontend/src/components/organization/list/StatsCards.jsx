import { Grid } from "@mui/material";

import DashboardStatCard from "../../dashboard/DashboardStatCard";

export default function StatsCards({ items = [] }) {
  return (
    <Grid container spacing={{ xs: 1.5, sm: 3 }} sx={{ mb: 3 }}>
      {items.map((item) => (
        <Grid
          key={item.title}
          sx={{ minWidth: 0 }}
          size={{ xs: 6, sm: 6, lg: 3 }}
        >
          <DashboardStatCard
            icon={item.icon}
            value={item.value}
            label={item.title}
            variant="dashboard"
          />
        </Grid>
      ))}
    </Grid>
  );
}
