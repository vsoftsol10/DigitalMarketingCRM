export function toggleContentTypeSelection(selectedValues = [], contentType) {
  const selected = Array.isArray(selectedValues) ? selectedValues : [];
  const uniqueSelection = [...new Set(selected)];

  if (uniqueSelection.includes(contentType)) {
    return uniqueSelection.filter((value) => value !== contentType);
  }

  return [...uniqueSelection, contentType];
}
