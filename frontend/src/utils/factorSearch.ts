export function matchesSavedFactor(
  factor: { name?: string | null; expression: string; note?: string | null; tags?: string[] },
  query: string,
): boolean {
  const needle = query.trim().toLowerCase();
  return !needle || [factor.name, factor.expression, factor.note, ...(factor.tags ?? [])]
    .some((part) => part?.toLowerCase().includes(needle));
}
