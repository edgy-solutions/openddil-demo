// Tactical-event severity carries two vocabularies in one column: the
// logistics scale (LOGISTICS_SEVERITY_*) and the configuration-compliance
// scale (CONFIG_STATUS_*). The token prefix names the axis, so the axis and a
// comparable band are recovered from it without changing the raw value.

export type SeverityAxis = 'logistics' | 'config' | 'unknown';
export type SeverityBand = 'critical' | 'degraded' | 'deviates' | 'ok' | 'not_reported';

export interface SeverityClass {
  axis: SeverityAxis;
  band: SeverityBand;
  /** The token as received, unchanged. */
  raw: string | null;
}

const LOGISTICS_PREFIX = 'LOGISTICS_SEVERITY_';
const CONFIG_PREFIX = 'CONFIG_STATUS_';

export const LOGISTICS_BANDS: Record<string, SeverityBand> = {
  CRITICAL: 'critical',
  NON_OPERATIONAL: 'critical',
  DEGRADED: 'degraded',
  OK: 'ok',
  NOMINAL: 'ok',
};

export const CONFIG_BANDS: Record<string, SeverityBand> = {
  NOT_MISSION_CAPABLE: 'deviates',
  MAJOR_DISCREPANCY: 'deviates',
  MINOR_DISCREPANCY: 'deviates',
  IN_COMPLIANCE: 'ok',
};

/** UNSPECIFIED, null, an unknown prefix and an unlisted suffix all make no
 *  claim: band not_reported, which renders neutral and never as ok. */
export function classifySeverity(raw: string | null): SeverityClass {
  const token = (raw ?? '').trim().toUpperCase();
  if (token.startsWith(LOGISTICS_PREFIX)) {
    const band = LOGISTICS_BANDS[token.slice(LOGISTICS_PREFIX.length)];
    return { axis: band ? 'logistics' : 'unknown', band: band ?? 'not_reported', raw };
  }
  if (token.startsWith(CONFIG_PREFIX)) {
    const band = CONFIG_BANDS[token.slice(CONFIG_PREFIX.length)];
    return { axis: band ? 'config' : 'unknown', band: band ?? 'not_reported', raw };
  }
  // A bare token (no prefix) counts only when it is exactly a known key.
  if (Object.hasOwn(LOGISTICS_BANDS, token)) return { axis: 'logistics', band: LOGISTICS_BANDS[token], raw };
  if (Object.hasOwn(CONFIG_BANDS, token)) return { axis: 'config', band: CONFIG_BANDS[token], raw };
  return { axis: 'unknown', band: 'not_reported', raw };
}

/** The event-feed filter options: an axis plus a band, never a substring. */
export type SeverityFilter = 'ALL' | 'LOGISTICS_CRITICAL' | 'LOGISTICS_DEGRADED' | 'CONFIG_DEVIATES';

export const SEVERITY_FILTERS: Array<{ value: SeverityFilter; label: string }> = [
  { value: 'ALL', label: 'All' },
  { value: 'LOGISTICS_CRITICAL', label: 'Logistics critical' },
  { value: 'LOGISTICS_DEGRADED', label: 'Logistics degraded' },
  { value: 'CONFIG_DEVIATES', label: 'Config deviates' },
];

export function matchesSeverityFilter(filter: SeverityFilter, c: SeverityClass): boolean {
  switch (filter) {
    case 'ALL': return true;
    case 'LOGISTICS_CRITICAL': return c.axis === 'logistics' && c.band === 'critical';
    case 'LOGISTICS_DEGRADED': return c.axis === 'logistics' && c.band === 'degraded';
    case 'CONFIG_DEVIATES': return c.axis === 'config' && c.band === 'deviates';
  }
}
