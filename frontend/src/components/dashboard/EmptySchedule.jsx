import { Box, Button, Typography } from "@mui/material";

import CalendarTodayOutlinedIcon from "@mui/icons-material/CalendarTodayOutlined";
import AddRoundedIcon from "@mui/icons-material/AddRounded";

export default function EmptySchedule({
  onCreatePost,
}) {
  return (
    <Box
      sx={{
        width: "100%",
        minWidth: 0,
        boxSizing: "border-box",
        minHeight: { xs: 240, sm: 360 },

        display: "flex",
        flexDirection: "column",

        justifyContent: "center",
        alignItems: "center",
        px: { xs: 2, sm: 0 },
      }}
    >
      <Box
        sx={{
          width: 58,
          height: 58,

          borderRadius: "50%",

          bgcolor: "#F1F5F9",

          display: "flex",
          justifyContent: "center",
          alignItems: "center",

          mb: 3,
        }}
      >
        <CalendarTodayOutlinedIcon
          sx={{
            color: "#64748B",
          }}
        />
      </Box>

      <Typography
        sx={{
          fontSize: 30,
          fontWeight: 700,
          color: "#1E293B",
          "@media (max-width: 599.95px)": {
            fontSize: 21,
            lineHeight: 1.3,
            overflowWrap: "anywhere",
            textAlign: "center",
          },
        }}
      >
        Nothing scheduled today
      </Typography>

      <Typography
        sx={{
          mt: 1,
          maxWidth: 420,

          textAlign: "center",

          fontSize: 16,
          color: "#64748B",
          lineHeight: 1.7,
          "@media (max-width: 599.95px)": { overflowWrap: "anywhere" },
        }}
      >
        Your calendar is clear. Create a post to fill today's schedule.
      </Typography>

      <Button
        variant="contained"
        startIcon={<AddRoundedIcon />}
        onClick={onCreatePost}
        sx={{
          mt: 4,
          height: 46,
          maxWidth: "100%",

          px: 3,

          borderRadius: "14px",

          textTransform: "none",

          fontWeight: 600,
          "@media (max-width: 599.95px)": {
            mt: 2.5,
            height: "auto",
            minHeight: 44,
            px: 2,
            whiteSpace: "normal",
          },

          boxShadow: "none",

          "&:hover": {
            boxShadow: "none",
          },
        }}
      >
        Create Post
      </Button>
    </Box>
  );
}
