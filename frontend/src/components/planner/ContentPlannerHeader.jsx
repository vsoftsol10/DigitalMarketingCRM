import { Box, Button, Stack, Typography } from "@mui/material";

import AddRoundedIcon from "@mui/icons-material/AddRounded";

import { TYPOGRAPHY } from "../../theme/typography";
import { plannerPrimaryButtonSx } from "./plannerUiSx";

export default function ContentPlannerHeader({ onCreateIdea }) {
  return (
    <Box
      sx={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "flex-start",
        flexWrap: "wrap",
        gap: 2,
        mb: { xs: 2.5, sm: 4 },
      }}
    >
      {/* Left */}

      <Box sx={{ minWidth: 0 }}>
        <Typography sx={{ ...TYPOGRAPHY.pageTitle, overflowWrap: "anywhere" }}>Content Planner</Typography>

        <Typography
          sx={{
            ...TYPOGRAPHY.pageDescription,
            mt: { xs: 0.5, sm: 1 },
            overflowWrap: "anywhere",
          }}
        >
          Plan and organize social media content.
        </Typography>
      </Box>

      {/* Right */}

      <Stack direction="row" spacing={{ xs: 1, sm: 2 }} sx={{ width: "auto", minWidth: 0 }}>
        {/* <Button
          variant="outlined"
          startIcon={<CalendarMonthOutlinedIcon />}
          onClick={onMonthlyPlan}
          sx={{
            height: 48,
            px: 3,

            borderRadius: "14px",

            ...TYPOGRAPHY.button,

            borderColor: "#CBD5E1",

            color: "#334155",

            bgcolor: "#FFFFFF",

            "&:hover": {
              borderColor: "#94A3B8",
              bgcolor: "#F8FAFC",
            },
          }}
        >
          Monthly Plan
        </Button> */}

        <Button
          variant="contained"
          startIcon={<AddRoundedIcon />}
          onClick={onCreateIdea}
          sx={{
            height: { xs: "auto", sm: 48 },
            minHeight: 44,
            px: { xs: 1.75, sm: 2.8 },
            py: { xs: 0.75, sm: 0 },
            ...TYPOGRAPHY.formButton,
            ...plannerPrimaryButtonSx,
            width: "auto",
          }}
        >
          New Idea
        </Button>
      </Stack>
    </Box>
  );
}
