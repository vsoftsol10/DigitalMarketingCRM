import { Grid } from "@mui/material";

import BusinessOutlinedIcon from "@mui/icons-material/BusinessOutlined";
import ShareOutlinedIcon from "@mui/icons-material/ShareOutlined";
import CalendarTodayOutlinedIcon from "@mui/icons-material/CalendarTodayOutlined";
import CampaignOutlinedIcon from "@mui/icons-material/CampaignOutlined";

import DashboardStatCard from "./DashboardStatCard";

export default function DashboardStats({ statistics }) {
  const items = [
    {
      label: "Total Organizations",
      value: statistics?.total_organizations ?? 0,
      icon: BusinessOutlinedIcon,
      tone: "violet",
    },
    {
      label: "Connected Social Accounts",
      value: statistics?.connected_social_accounts ?? 0,
      icon: ShareOutlinedIcon,
      tone: "rose",
    },
    {
      label: "Scheduled Posts Today",
      value: statistics?.scheduled_posts_today ?? 0,
      icon: CalendarTodayOutlinedIcon,
      tone: "mint",
    },
    {
      label: "Published Posts Today",
      value: statistics?.published_posts_today ?? 0,
      icon: CampaignOutlinedIcon,
      tone: "sky",
    },
  ];

  return (
    <Grid container spacing={{ xs: 1.5, sm: 3 }}>
      {items.map((item) => (
        <Grid
          key={item.label}
          sx={{ minWidth: 0 }}
          size={{
            xs: 6,
            sm: 6,
            lg: 3,
          }}
        >
          <DashboardStatCard {...item} variant="dashboard" />
        </Grid>
      ))}
    </Grid>
  );
}
