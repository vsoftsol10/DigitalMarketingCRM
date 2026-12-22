export function updateCalendarFilters(filters, field, value) {
  const changedScope = (field === "organization" || field === "platform")
    && filters[field] !== value;
  return { ...filters, [field]: value, ...(changedScope ? { socialAccount: "" } : {}) };
}

export function getCalendarAccountOptions(accounts, filters) {
  return accounts.filter((account) => (
    (!filters.organization || account.organization_id === filters.organization)
    && (!filters.platform || account.platform === filters.platform)
  ));
}
