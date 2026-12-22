import test from "node:test";
import assert from "node:assert/strict";
import dayjs from "dayjs";
import { getCalendarGridRange } from "./calendarDateRange.js";
import { getCalendarAccountOptions, updateCalendarFilters } from "./calendarFilters.js";

test("grid query includes adjacent days across the year boundary", () => {
  const { start, end } = getCalendarGridRange(dayjs("2027-01-31"));
  assert.equal(start.format("YYYY-MM-DD"), "2026-12-27");
  assert.equal(end.format("YYYY-MM-DD"), "2027-02-06");
});

test("grid query includes leap day and ends on Saturday", () => {
  const { start, end } = getCalendarGridRange(dayjs("2028-02-29"));
  assert.equal(start.format("YYYY-MM-DD"), "2028-01-30");
  assert.equal(end.format("YYYY-MM-DD"), "2028-03-04");
});

test("changing organization or platform clears the dependent account", () => {
  const filters = { organization: "ORG1", platform: "FACEBOOK", socialAccount: "account1" };
  assert.equal(updateCalendarFilters(filters, "organization", "ORG2").socialAccount, "");
  assert.equal(updateCalendarFilters(filters, "platform", "INSTAGRAM").socialAccount, "");
  assert.equal(updateCalendarFilters(filters, "organization", "ORG1").socialAccount, "account1");
  assert.equal(updateCalendarFilters(filters, "status", "FAILED").socialAccount, "account1");
});

test("account options honor both organization and platform", () => {
  const accounts = [
    { value: "a", organization_id: "ORG1", platform: "FACEBOOK" },
    { value: "b", organization_id: "ORG1", platform: "INSTAGRAM" },
    { value: "c", organization_id: "ORG2", platform: "FACEBOOK" },
  ];
  assert.deepEqual(getCalendarAccountOptions(accounts, { organization: "ORG1", platform: "FACEBOOK" })
    .map((account) => account.value), ["a"]);
  assert.equal(getCalendarAccountOptions(accounts, {}).length, 3);
});
