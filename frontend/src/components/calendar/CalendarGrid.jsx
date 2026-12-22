import { Box, Typography } from "@mui/material";
import dayjs from "dayjs";

import CalendarDayCell from "./CalendarDayCell";

import { TYPOGRAPHY } from "../../theme/typography";
import { calendarGlassSurfaceSx } from "./calendarGlassSx";
import { getCalendarGridRange } from "../../utils/calendarDateRange";

const WEEK_DAYS = [
  "Sun",
  "Mon",
  "Tue",
  "Wed",
  "Thu",
  "Fri",
  "Sat",
];

function createCalendarDays(currentDate) {
  const { start, end } = getCalendarGridRange(currentDate);
  const days = [];
  for (let day = start; !day.isAfter(end, "day"); day = day.add(1, "day")) {
    days.push(day);
  }
  return days;
}

export default function CalendarGrid({
  currentDate = dayjs(),
  events = [],
  onEventClick,
}) {
  const calendarDays =
    createCalendarDays(currentDate);

  return (
    <Box
      role="region"
      aria-label="Calendar dates and events. Scroll horizontally to see all seven days."
      tabIndex={0}
      sx={{
        width: "100%",
        minWidth: 0,

        ...calendarGlassSurfaceSx,
        borderRadius: { xs: "16px", sm: "18px" },

        overflowX: "auto",
        overflowY: "hidden",
        overscrollBehaviorX: "contain",
        WebkitOverflowScrolling: "touch",
        scrollbarWidth: "thin",
        scrollbarColor: "#CCD5E5 transparent",
        "&::-webkit-scrollbar": { height: 6 },
        "&::-webkit-scrollbar-thumb": { background: "#CCD5E5", borderRadius: 8 },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: 2,
        },
      }}
    >
      <Box sx={{ minWidth: { xs: 680, md: 720, lg: 0 } }}>
      {/* =================================
          WEEK HEADER
      ================================= */}

      <Box
        sx={{
          display: "grid",

          gridTemplateColumns:
            "repeat(7, minmax(0, 1fr))",

          borderBottom: "1px solid",

          borderColor: "#E3E8F2",
          background: "#F8FAFF",
        }}
      >
        {WEEK_DAYS.map((day) => (
          <Box
            key={day}
            sx={{
              minHeight: { xs: 38, sm: 42 },

              px: { xs: 0.5, sm: 1 },

              display: "flex",

              alignItems: "center",

              justifyContent: "center",

              borderRight: "1px solid",

              borderColor: "#E7EAF2",

              "&:last-child": {
                borderRight: "none",
              },
            }}
          >
            <Typography
              sx={{
                ...TYPOGRAPHY.inputLabel,

                fontWeight: 600,

                color: "text.secondary",
              }}
            >
              {day}
            </Typography>
          </Box>
        ))}
      </Box>

      {/* =================================
          CALENDAR DAYS
      ================================= */}

      <Box
        sx={{
          display: "grid",

          gridTemplateColumns:
            "repeat(7, minmax(0, 1fr))",
        }}
      >
        {calendarDays.map((date) => (
          <CalendarDayCell
            key={date.format(
              "YYYY-MM-DD",
            )}
            date={date}
            currentDate={currentDate}
            events={events}
            onEventClick={
              onEventClick
            }
          />
        ))}
      </Box>
      </Box>
    </Box>
  );
}
