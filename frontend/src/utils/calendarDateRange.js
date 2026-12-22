// Match the Sunday-to-Saturday cells displayed by CalendarGrid.
export function getCalendarGridRange(currentDate) {
  const first = currentDate.startOf("month");
  const last = currentDate.endOf("month").startOf("day");
  return {
    start: first.subtract(first.day(), "day"),
    end: last.add(6 - last.day(), "day"),
  };
}
