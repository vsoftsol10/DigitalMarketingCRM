import { Grid } from "@mui/material";

export default function DashboardLayout({
  schedule,
  notifications,
  recentActivity,
  quickActions,
}) {
  return (
    <Grid
      container
      spacing={{ xs: 2, sm: 3 }}
      sx={{
        mt: { xs: 2, sm: 3 },
        minWidth: 0,
      }}
    >
      {/* Schedule */}

      <Grid
        size={{
          xs: 12,
          md: 8,
        }}
        sx={{ minWidth: 0 }}
      >
        {schedule}
      </Grid>

      {/* Notifications */}

      <Grid
        size={{
          xs: 12,
          md: 4,
        }}
        sx={{ minWidth: 0 }}
      >
        {notifications}
      </Grid>

      {/* Recent Activity */}

      <Grid
        size={{
          xs: 12,
          md: 8,
        }}
        sx={{ minWidth: 0 }}
      >
        {recentActivity}
      </Grid>

      {/* Quick Actions */}

      <Grid
        size={{
          xs: 12,
          md: 4,
        }}
        sx={{ minWidth: 0 }}
      >
        {quickActions}
      </Grid>
    </Grid>
  );
}
