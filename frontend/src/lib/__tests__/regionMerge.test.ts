// regionMerge -- theater-level merges over the per-region combined entries.
import { describe, expect, it } from 'vitest';
import type {
  RegionFleetEntry, RegionTopFactorsEntry, RegionWearTrendsEntry,
} from '../regionReads';
import { mergeTopFactors, mergeWearTrends, sumFleetBuckets } from '../regionMerge';

const marks = { observed_at: null, merged_lossy: false, partial_count: 1, rows_left_out: 0 };
const fleet = (id: string, n: number | null): RegionFleetEntry => ({
  region_id: id, nominal: n, degraded: n, critical: n, non_operational: n,
  destroyed: n, deactivated: n, removed: n, asset_count: n === null ? null : n * 4,
  ...marks, partial_count: n === null ? 0 : 1,
});
const factors = (id: string, f: RegionTopFactorsEntry['factors']): RegionTopFactorsEntry =>
  ({ region_id: id, factors: f, ...marks });
const wear = (id: string, c: RegionWearTrendsEntry['components']): RegionWearTrendsEntry =>
  ({ region_id: id, components: c, ...marks });
const comp = (component_id: string, unit: string | null, mean: number | null, asset_count: number) =>
  ({ component_id, unit, mean_rul_remaining: mean, asset_count });

describe('sumFleetBuckets', () => {
  it('sums the regions that have counts', () => {
    const r = sumFleetBuckets([fleet('a', 1), fleet('b', 2)]);
    expect(r.totals).toEqual({ nominal: 3, degraded: 3, critical: 3, non_operational: 3, asset_count: 12 });
    expect(r.regionsWithoutCounts).toBe(0);
  });

  it('leaves out a region with null counts and counts it', () => {
    const r = sumFleetBuckets([fleet('a', 1), fleet('b', null)]);
    expect(r.totals?.nominal).toBe(1);
    expect(r.totals?.asset_count).toBe(4);
    expect(r.regionsWithoutCounts).toBe(1);
  });

  it('has no totals, not zero totals, when no region has counts', () => {
    const r = sumFleetBuckets([fleet('a', null), fleet('b', null)]);
    expect(r.totals).toBeNull();
    expect(r.regionsWithoutCounts).toBe(2);
    expect(sumFleetBuckets([])).toEqual({ totals: null, regionsWithoutCounts: 0 });
  });
});

describe('mergeTopFactors', () => {
  it('adds counts and breakdowns across regions, ranks, cuts to n', () => {
    const r = mergeTopFactors([
      factors('a', [{ factor_id: 'x', count: 2, severity_breakdown: { OK: 2 } },
        { factor_id: 'y', count: 1, severity_breakdown: { OK: 1 } }]),
      factors('b', [{ factor_id: 'y', count: 4, severity_breakdown: { OK: 1, CRITICAL: 3 } }]),
    ], 1);
    expect(r.factors).toEqual([{ factor_id: 'y', count: 5, severity_breakdown: { OK: 2, CRITICAL: 3 } }]);
    expect(r.regionsWithoutFactors).toBe(0);
  });

  it('skips a region whose factors are null and counts it', () => {
    const r = mergeTopFactors([
      factors('a', null),
      factors('b', [{ factor_id: 'x', count: 1, severity_breakdown: {} }]),
    ], 10);
    expect(r.factors).toHaveLength(1);
    expect(r.regionsWithoutFactors).toBe(1);
  });

  it('makes the breakdown null as soon as one contribution with a count has none', () => {
    const a = factors('a', [{ factor_id: 'x', count: 2, severity_breakdown: { OK: 2 } }]);
    const b = factors('b', [{ factor_id: 'x', count: 1, severity_breakdown: null }]);
    expect(mergeTopFactors([a, b], 10).factors[0]).toEqual({ factor_id: 'x', count: 3, severity_breakdown: null });
    expect(mergeTopFactors([b, a], 10).factors[0].severity_breakdown).toBeNull();
  });

  it('a null breakdown with a count of 0 does not make it null', () => {
    const a = factors('a', [{ factor_id: 'x', count: 2, severity_breakdown: { OK: 2 } }]);
    const b = factors('b', [{ factor_id: 'x', count: 0, severity_breakdown: null }]);
    expect(mergeTopFactors([a, b], 10).factors[0].severity_breakdown).toEqual({ OK: 2 });
    expect(mergeTopFactors([b, a], 10).factors[0].severity_breakdown).toEqual({ OK: 2 });
  });
});

describe('mergeWearTrends', () => {
  it('keeps the same component in two units as two lines', () => {
    // FAILS BEFORE: the old useRegionWearTrends matched on component id alone
    // and merged these into one line (mean 55 over 4 assets).
    const r = mergeWearTrends([
      wear('a', [comp('engine', 'hours', 100, 2)]),
      wear('b', [comp('engine', 'cycles', 10, 2)]),
    ]);
    expect(r.components).toHaveLength(2);
    expect(r.components.map((c) => c.unit).sort()).toEqual(['cycles', 'hours']);
    expect(r.components.find((c) => c.unit === 'hours')?.mean_rul_remaining).toBe(100);
  });

  it('does not merge a null unit with an empty-text unit', () => {
    const r = mergeWearTrends([
      wear('a', [comp('engine', null, 10, 1)]),
      wear('b', [comp('engine', '', 20, 1)]),
    ]);
    expect(r.components).toHaveLength(2);
    expect(r.components.map((c) => c.unit)).toEqual([null, '']);
  });

  it('does not collide on a unit that looks like the old key separator', () => {
    const r = mergeWearTrends([wear('a', [comp('e', 'x|y', 1, 1), comp('e|x', 'y', 3, 1)])]);
    expect(r.components).toHaveLength(2);
  });

  it('weights means by asset count within one key', () => {
    const r = mergeWearTrends([
      wear('a', [comp('e', 'h', 10, 1)]),
      wear('b', [comp('e', 'h', 40, 3)]),
    ]);
    expect(r.components).toEqual([comp('e', 'h', 32.5, 4)]);
  });

  it('a null mean adds nothing to the sum or the weight', () => {
    const r = mergeWearTrends([
      wear('a', [comp('e', 'h', 10, 2)]),
      wear('b', [comp('e', 'h', null, 5)]),
    ]);
    expect(r.components).toEqual([comp('e', 'h', 10, 7)]);
  });

  it('a component with no weight has a null mean', () => {
    const only = mergeWearTrends([wear('a', [comp('e', 'h', null, 3)])]);
    expect(only.components[0].mean_rul_remaining).toBeNull();
    const zero = mergeWearTrends([wear('a', [comp('e', 'h', 5, 0)])]);
    expect(zero.components[0].mean_rul_remaining).toBeNull();
  });

  it('skips a region whose components are null and counts it', () => {
    const r = mergeWearTrends([wear('a', null), wear('b', [comp('e', 'h', 1, 1)])]);
    expect(r.components).toHaveLength(1);
    expect(r.regionsWithoutComponents).toBe(1);
  });
});
