// regionFormat -- wording shared by the panels that show the combined region
// reads. Unknown is shown as an em dash, never as a number.

export const NO_FIGURE = '—';
export const NO_READABLE_ROWS = 'no readable rows';
export const REGION_READ_ERROR = 'Region rollup unavailable';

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

/** What a panel needs from a region read besides its data. */
export interface PanelRead {
  absent: boolean;
  isError: boolean;
  rowsLeftOut: number;
}
