import { Grid } from "@mui/material";

import LightbulbOutlinedIcon from "@mui/icons-material/LightbulbOutlined";
import CalendarMonthOutlinedIcon from "@mui/icons-material/CalendarMonthOutlined";
import CheckCircleOutlineRoundedIcon from "@mui/icons-material/CheckCircleOutlineRounded";
import RadioButtonUncheckedRoundedIcon from "@mui/icons-material/RadioButtonUncheckedRounded";

import ContentPlannerStatCard from "./ContentPlannerStatCard";

export default function ContentPlannerStats({ statistics = {} }) {
  const items = [
    {
      label: "Total Ideas",
      value: statistics.total_ideas ?? 0,
      icon: LightbulbOutlinedIcon,
      tone: "violet",
    },
    {
      label: "Planned This Month",
      value: statistics.planned_this_month ?? 0,
      icon: CalendarMonthOutlinedIcon,
      tone: "rose",
    },
    {
      label: "Using Content Planner",
      value: statistics.using_content_planner ?? 0,
      icon: CheckCircleOutlineRoundedIcon,
      tone: "mint",
    },
    {
      label: "Not Using Content Planner",
      value: statistics.not_using_content_planner ?? 0,
      icon: RadioButtonUncheckedRoundedIcon,
      tone: "sky",
    },
  ];

  return (
    <Grid container spacing={{ xs: 1.5, sm: 3 }}>
      {items.map((item) => (
        <Grid
          key={item.label}
          size={{
            xs: 6,
            sm: 6,
            lg: 3,
          }}
        >
          <ContentPlannerStatCard {...item} />
        </Grid>
      ))}
    </Grid>
  );
}
