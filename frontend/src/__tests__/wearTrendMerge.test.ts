import { describe, expect, it } from 'vitest';
import { mergeWearTrendPartials, type RegionWearTrends } from '../lib/wearTrendMerge';

function partial(region_id: string, components: RegionWearTrends['components'], observed_at: string | null = null): RegionWearTrends {
  return { region_id, components, observed_at, merged_lossy: false, partial_count: 1 };
}

describe('mergeWearTrendPartials', () => {
  it('keeps one partial as it is', () => {
    const out = mergeWearTrendPartials([
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 100, asset_count: 2 }]),
    ]);
    expect(out).toHaveLength(1);
    expect(out[0].partial_count).toBe(1);
    expect(out[0].merged_lossy).toBe(false);
    expect(out[0].components).toEqual([{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 100, asset_count: 2 }]);
  });

  it('never means across units: same component, two units, two rows', () => {
    const out = mergeWearTrendPartials([
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 100, asset_count: 1 }]),
      partial('r1', [{ component_id: 'engine', unit: 'cycles', mean_rul_remaining: 4000, asset_count: 3 }]),
    ]);
    expect(out).toHaveLength(1);
    const rows = [...out[0].components].sort((a, b) => a.unit.localeCompare(b.unit));
    expect(rows).toEqual([
      { component_id: 'engine', unit: 'cycles', mean_rul_remaining: 4000, asset_count: 3 },
      { component_id: 'engine', unit: 'hours', mean_rul_remaining: 100, asset_count: 1 },
    ]);
    expect(out[0].partial_count).toBe(2);
  });

  it('weights the mean by asset_count for the same component and unit', () => {
    const out = mergeWearTrendPartials([
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 10, asset_count: 1 }]),
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 100, asset_count: 13 }]),
    ]);
    const [row] = out[0].components;
    expect(row.asset_count).toBe(14);
    expect(row.mean_rul_remaining).toBeCloseTo((10 * 1 + 100 * 13) / 14, 10);
  });

  it('merges three partials, mixing a shared unit and a second unit', () => {
    const out = mergeWearTrendPartials([
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 50, asset_count: 2 }]),
      partial('r1', [
        { component_id: 'engine', unit: 'cycles', mean_rul_remaining: 900, asset_count: 1 },
        { component_id: 'engine', unit: 'hours', mean_rul_remaining: 80, asset_count: 2 },
      ]),
      partial('r1', [{ component_id: 'engine', unit: 'cycles', mean_rul_remaining: 300, asset_count: 2 }]),
    ]);
    const byUnit = Object.fromEntries(out[0].components.map((c) => [c.unit, c]));
    expect(Object.keys(byUnit).sort()).toEqual(['cycles', 'hours']);
    expect(byUnit.hours.asset_count).toBe(4);
    expect(byUnit.hours.mean_rul_remaining).toBeCloseTo(65, 10);
    expect(byUnit.cycles.asset_count).toBe(3);
    expect(byUnit.cycles.mean_rul_remaining).toBeCloseTo(500, 10);
    expect(out[0].partial_count).toBe(3);
  });

  it('keeps regions apart and takes the earliest observed_at', () => {
    const out = mergeWearTrendPartials([
      partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 10, asset_count: 1 }], '2026-12-19T10:00:00Z'),
      partial('r2', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 90, asset_count: 1 }], '2026-12-19T09:00:00Z'),
      partial('r1', [], '2026-12-19T08:00:00Z'),
    ]);
    const r1 = out.find((r) => r.region_id === 'r1')!;
    const r2 = out.find((r) => r.region_id === 'r2')!;
    expect(r1.components).toEqual([{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 10, asset_count: 1 }]);
    expect(r1.observed_at).toBe('2026-12-19T08:00:00Z');
    expect(r1.merged_lossy).toBe(true);
    expect(r2.partial_count).toBe(1);
  });

  it('does not change its input partials', () => {
    const a = partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 10, asset_count: 1 }]);
    const b = partial('r1', [{ component_id: 'engine', unit: 'hours', mean_rul_remaining: 30, asset_count: 1 }]);
    mergeWearTrendPartials([a, b]);
    expect(a.components[0]).toEqual({ component_id: 'engine', unit: 'hours', mean_rul_remaining: 10, asset_count: 1 });
  });
});
