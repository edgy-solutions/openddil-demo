// "Not yet known" is its own render state: a value the surface has not
// received yet. It is distinct from a measured zero, and from the dash
// (U+2014) that means probe-down or "no claim".
export const NOT_YET = '…';
export const NOT_YET_LABEL = 'not yet known';

/** A count as shown on screen: NOT_YET until a reading exists. */
export function formatCount(n: number | null | undefined): string {
  return n == null ? NOT_YET : String(n);
}
