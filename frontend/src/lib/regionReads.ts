// =============================================================================
// regionReads -- the three combined regional rollup reads
// =============================================================================
// GET /region/fleet-summary, /region/top-factors, /region/wear-trends
// (gateway/pep.py, gateway/region_combine.py). The gateway combines the
// releasability-class partials; the browser reads one entry per region.
//
// Answer body: { regions: [...], rows_left_out: <int> }, and for top factors
// also factors_may_be_cut: true. Every region entry ends with observed_at,
// merged_lossy, partial_count and rows_left_out.
//
// UNKNOWN IS NEVER A NUMBER. A null in the answer stays null in the types
// returned here. A region whose rows were all left out is still served, with
// partial_count 0 and null where its data would be.
//
// Validation is strict and all-or-nothing: one entry that does not fit makes
// the whole answer an error. Nothing is coerced and no single entry is
// dropped. The error message names the shape that failed, never a value.
//
// A result that gave no figures says why. An absent result carries the status
// (401, 403 or 404). An error carries a `reason` from a fixed vocabulary:
// network, status <n>, not JSON, shape, refused, refused: <Refused message>.
// A reason never holds a value taken from an answer or the text of a thrown
// error. The Refused messages are safe to include: each names a field and the
// shape it should have, never a value (keep it that way when adding one).
//
// Pure functions, fetchFn injected, so they test in vitest's node environment.

export type RegionNullableCount = number | null;

export interface RegionEntryMarks {
  observed_at: string | null;
  merged_lossy: boolean;
  partial_count: number;
  rows_left_out: number;
}

export interface RegionFleetEntry extends RegionEntryMarks {
  region_id: string;
  nominal: RegionNullableCount;
  degraded: RegionNullableCount;
  critical: RegionNullableCount;
  non_operational: RegionNullableCount;
  destroyed: RegionNullableCount;
  deactivated: RegionNullableCount;
  removed: RegionNullableCount;
  asset_count: RegionNullableCount;
}

export interface RegionFactorEntry {
  factor_id: string;
  count: number;
  /** Severity name -> count; null when the breakdown is not known. */
  severity_breakdown: Record<string, number> | null;
}

export interface RegionTopFactorsEntry extends RegionEntryMarks {
  region_id: string;
  /** Null when every row of the region was left out. */
  factors: RegionFactorEntry[] | null;
}

export interface RegionWearComponentEntry {
  component_id: string;
  unit: string | null;
  mean_rul_remaining: number | null;
  asset_count: number;
}

export interface RegionWearTrendsEntry extends RegionEntryMarks {
  region_id: string;
  /** Null when every row of the region was left out. */
  components: RegionWearComponentEntry[] | null;
}

export type RegionReadResult<T> =
  | { kind: 'ok'; regions: T[]; rowsLeftOut: number }
  | { kind: 'absent'; status: number }
  | { kind: 'error'; message: string; reason: string };

export type LoadRegionFleetSummaryResult = RegionReadResult<RegionFleetEntry>;
export type LoadRegionTopFactorsResult =
  | { kind: 'ok'; regions: RegionTopFactorsEntry[]; rowsLeftOut: number; factorsMayBeCut: boolean }
  | { kind: 'absent'; status: number }
  | { kind: 'error'; message: string; reason: string };
export type LoadRegionWearTrendsResult = RegionReadResult<RegionWearTrendsEntry>;

// --- strict readers --------------------------------------------------------

/** Thrown with the name of the shape that failed; never carries a value. */
class Refused extends Error {}

type Obj = Record<string, unknown>;

function isObj(v: unknown): v is Obj {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function need(o: Obj, key: string, what: string): unknown {
  if (!Object.prototype.hasOwnProperty.call(o, key)) throw new Refused(`${what}.${key} missing`);
  return o[key];
}

function isCount(v: unknown): v is number {
  return typeof v === 'number' && Number.isInteger(v) && v >= 0;
}

function count(o: Obj, key: string, what: string): number {
  const v = need(o, key, what);
  if (!isCount(v)) throw new Refused(`${what}.${key} is not a count`);
  return v;
}

function nullableCount(o: Obj, key: string, what: string): number | null {
  const v = need(o, key, what);
  if (v === null) return null;
  if (!isCount(v)) throw new Refused(`${what}.${key} is not a count or null`);
  return v;
}

function text(o: Obj, key: string, what: string): string {
  const v = need(o, key, what);
  if (typeof v !== 'string') throw new Refused(`${what}.${key} is not text`);
  return v;
}

function nullableText(o: Obj, key: string, what: string): string | null {
  const v = need(o, key, what);
  if (v === null) return null;
  if (typeof v !== 'string') throw new Refused(`${what}.${key} is not text or null`);
  return v;
}

function nullableFinite(o: Obj, key: string, what: string): number | null {
  const v = need(o, key, what);
  if (v === null) return null;
  if (typeof v !== 'number' || !Number.isFinite(v)) {
    throw new Refused(`${what}.${key} is not a finite number or null`);
  }
  return v;
}

function bool(o: Obj, key: string, what: string): boolean {
  const v = need(o, key, what);
  if (typeof v !== 'boolean') throw new Refused(`${what}.${key} is not a boolean`);
  return v;
}

function entryObj(v: unknown, what: string): Obj {
  if (!isObj(v)) throw new Refused(`${what} is not an object`);
  return v;
}

function list(v: unknown, what: string): unknown[] {
  if (!Array.isArray(v)) throw new Refused(`${what} is not a list`);
  return v;
}

function marks(o: Obj, what: string): RegionEntryMarks {
  return {
    observed_at: nullableText(o, 'observed_at', what),
    merged_lossy: bool(o, 'merged_lossy', what),
    partial_count: count(o, 'partial_count', what),
    rows_left_out: count(o, 'rows_left_out', what),
  };
}

const FLEET_COUNTS = [
  'nominal', 'degraded', 'critical', 'non_operational',
  'destroyed', 'deactivated', 'removed', 'asset_count',
] as const;

function readFleet(v: unknown): RegionFleetEntry {
  const w = 'fleet region';
  const o = entryObj(v, w);
  return {
    region_id: text(o, 'region_id', w),
    nominal: nullableCount(o, FLEET_COUNTS[0], w),
    degraded: nullableCount(o, FLEET_COUNTS[1], w),
    critical: nullableCount(o, FLEET_COUNTS[2], w),
    non_operational: nullableCount(o, FLEET_COUNTS[3], w),
    destroyed: nullableCount(o, FLEET_COUNTS[4], w),
    deactivated: nullableCount(o, FLEET_COUNTS[5], w),
    removed: nullableCount(o, FLEET_COUNTS[6], w),
    asset_count: nullableCount(o, FLEET_COUNTS[7], w),
    ...marks(o, w),
  };
}

function readBreakdown(o: Obj, w: string): Record<string, number> | null {
  const v = need(o, 'severity_breakdown', w);
  if (v === null) return null;
  if (!isObj(v)) throw new Refused(`${w}.severity_breakdown is not an object or null`);
  const out: Record<string, number> = {};
  for (const [k, n] of Object.entries(v)) {
    if (typeof n !== 'number' || !Number.isFinite(n)) {
      throw new Refused(`${w}.severity_breakdown holds a value that is not a finite number`);
    }
    out[k] = n;
  }
  return out;
}

function readTopFactors(v: unknown): RegionTopFactorsEntry {
  const w = 'top-factors region';
  const o = entryObj(v, w);
  const rawFactors = need(o, 'factors', w);
  let factors: RegionFactorEntry[] | null = null;
  if (rawFactors !== null) {
    factors = list(rawFactors, `${w}.factors`).map((f) => {
      const fw = 'top-factors factor';
      const fo = entryObj(f, fw);
      return {
        factor_id: text(fo, 'factor_id', fw),
        count: count(fo, 'count', fw),
        severity_breakdown: readBreakdown(fo, fw),
      };
    });
  }
  return { region_id: text(o, 'region_id', w), factors, ...marks(o, w) };
}

function readWear(v: unknown): RegionWearTrendsEntry {
  const w = 'wear-trends region';
  const o = entryObj(v, w);
  const rawComponents = need(o, 'components', w);
  let components: RegionWearComponentEntry[] | null = null;
  if (rawComponents !== null) {
    components = list(rawComponents, `${w}.components`).map((c) => {
      const cw = 'wear-trends component';
      const co = entryObj(c, cw);
      return {
        component_id: text(co, 'component_id', cw),
        unit: nullableText(co, 'unit', cw),
        mean_rul_remaining: nullableFinite(co, 'mean_rul_remaining', cw),
        asset_count: count(co, 'asset_count', cw),
      };
    });
  }
  return { region_id: text(o, 'region_id', w), components, ...marks(o, w) };
}

// --- shared request --------------------------------------------------------

type Body =
  | { kind: 'body'; body: Obj; regions: unknown[]; rowsLeftOut: number }
  | { kind: 'absent'; status: number }
  | { kind: 'error'; message: string; reason: string };

async function request(path: string, label: string, fetchFn: typeof fetch): Promise<Body> {
  let res: Response;
  try {
    res = await fetchFn(path, { credentials: 'same-origin' });
  } catch (err) {
    return {
      kind: 'error',
      message: err instanceof Error ? err.message : `${label} request failed`,
      reason: 'network',
    };
  }
  if (res.status === 401 || res.status === 403 || res.status === 404) {
    return { kind: 'absent', status: res.status };
  }
  if (!res.ok) {
    return { kind: 'error', message: `${label} request failed (${res.status})`, reason: `status ${res.status}` };
  }
  let parsed: unknown;
  try {
    parsed = await res.json();
  } catch {
    return { kind: 'error', message: `${label} answer is not JSON`, reason: 'not JSON' };
  }
  if (!isObj(parsed) || !Array.isArray(parsed.regions) || !isCount(parsed.rows_left_out)) {
    return {
      kind: 'error',
      message: `${label} answer does not have the shape {regions, rows_left_out}`,
      reason: 'shape',
    };
  }
  return { kind: 'body', body: parsed, regions: parsed.regions, rowsLeftOut: parsed.rows_left_out };
}

function refusal(label: string, err: unknown): { kind: 'error'; message: string; reason: string } {
  return err instanceof Refused
    ? { kind: 'error', message: `${label} answer refused: ${err.message}`, reason: `refused: ${err.message}` }
    : { kind: 'error', message: `${label} answer refused`, reason: 'refused' };
}

async function load<T>(
  path: string,
  label: string,
  readEntry: (v: unknown) => T,
  fetchFn: typeof fetch,
): Promise<RegionReadResult<T>> {
  const r = await request(path, label, fetchFn);
  if (r.kind !== 'body') return r;
  try {
    return { kind: 'ok', regions: r.regions.map(readEntry), rowsLeftOut: r.rowsLeftOut };
  } catch (err) {
    return refusal(label, err);
  }
}

export function loadRegionFleetSummary(
  fetchFn: typeof fetch = fetch,
): Promise<LoadRegionFleetSummaryResult> {
  return load('/region/fleet-summary', 'fleet summary', readFleet, fetchFn);
}

export function loadRegionWearTrends(
  fetchFn: typeof fetch = fetch,
): Promise<LoadRegionWearTrendsResult> {
  return load('/region/wear-trends', 'wear trends', readWear, fetchFn);
}

export async function loadRegionTopFactors(
  fetchFn: typeof fetch = fetch,
): Promise<LoadRegionTopFactorsResult> {
  const label = 'top factors';
  const r = await request('/region/top-factors', label, fetchFn);
  if (r.kind !== 'body') return r;
  if (typeof r.body.factors_may_be_cut !== 'boolean') {
    return refusal(label, new Refused('factors_may_be_cut is not a boolean'));
  }
  try {
    return {
      kind: 'ok',
      regions: r.regions.map(readTopFactors),
      rowsLeftOut: r.rowsLeftOut,
      factorsMayBeCut: r.body.factors_may_be_cut,
    };
  } catch (err) {
    return refusal(label, err);
  }
}
