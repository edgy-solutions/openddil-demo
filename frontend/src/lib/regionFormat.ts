// regionFormat -- wording shared by the panels that show the combined region
// reads. Unknown is shown as an em dash, never as a number.

export const NO_FIGURE = '—';
export const NO_READABLE_ROWS = 'no readable rows';
export const REGION_READ_ERROR = 'Region rollup unavailable';
/** The route answered 401, 403 or 404: nothing is on its way, so the panel
 *  does not say it is awaiting a first row. */
export const REGION_READ_ABSENT = 'Region rollup not offered here';

/** Shown before the first answer of a region read has arrived. */
export const REGION_READ_LOADING = 'Loading region rollup…';
/** The answer holds regions, and none of them gave this panel anything readable. */
export const REGION_NONE_READABLE = 'No region could be read';

/** A count that may be unknown. */
export function figure(n: number | null): string {
  return n === null ? NO_FIGURE : String(n);
}

export function rowsLeftOutText(n: number): string {
  return `${n} row(s) could not be read and are not in these figures`;
}

export function regionsWithoutRowsText(n: number): string {
  return `${n} region(s) with no readable rows, not in these totals`;
}

/**
 * Rows left out that are on no region's entry, because their region could
 * not be read. The answer's own count holds every row left out; each entry's
 * count holds the ones whose region was readable. A panel that shows the
 * per-region counts shows this remainder beside them, not the whole count,
 * so no row is said twice.
 */
export function rowsNamingNoRegion(total: number, entries: { rows_left_out: number }[]): number {
  let onRegions = 0;
  for (const e of entries) onRegions += e.rows_left_out;
  return Math.max(0, total - onRegions);
}

export function rowsNamingNoRegionText(n: number): string {
  return `${n} row(s) could not be read and name no region; they are in no region's figures`;
}

/** Shown where a wear line has no unit: the mean beside it is in an unknown unit. */
export const UNIT_NOT_STATED = 'unit not stated';

/** What a panel needs from a region read. */
export interface PanelRead {
  isLoading: boolean;
  absent: boolean;
  isError: boolean;
  rowsLeftOut: number;
  data: { rows_left_out: number }[];
}
