// @vitest-environment jsdom
// useMunitionsStockpile -- a missing ammo reading is null, never an empty store.
import { describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

let rows: unknown[] = [];
vi.mock('../useCapabilityState', () => ({
  useAllCapabilityState: () => ({ data: rows, isLoading: false, isError: false }),
}));

import { rollupByType, totalsOf, useMunitionsStockpile } from '../useMunitionsStockpile';

function entriesFor(ammo: unknown[]) {
  rows = [{
    asset_id: 'L1',
    capabilities: ammo.map((a, i) => ({ capability_id: `c${i}`, ammo: a })),
  }];
  return renderHook(() => useMunitionsStockpile()).result.current.entries;
}

describe('useMunitionsStockpile ammo reading', () => {
  it('is null for missing, empty and non-numeric ammo', () => {
    const e = entriesFor([undefined, null, '', 'abc', NaN, Infinity]);
    expect(e.map((x) => x.current_ammo)).toEqual([null, null, null, null, null, null]);
    expect(e.map((x) => x.expended)).toEqual([null, null, null, null, null, null]);
    expect(e.map((x) => x.initial_ammo)).toEqual([0, 0, 0, 0, 0, 0]);
  });

  it('keeps a real 0 as 0 and parses a numeric string', () => {
    const e = entriesFor([0, '4']);
    expect(e.map((x) => x.current_ammo)).toEqual([0, 4]);
    expect(e.map((x) => x.expended)).toEqual([0, 0]);
    expect(e.map((x) => x.initial_ammo)).toEqual([0, 4]);
  });

  it('does not move the max-seen on a null reading', () => {
    rows = [{ asset_id: 'L1', capabilities: [{ capability_id: 'c', ammo: 6 }] }];
    const { result, rerender } = renderHook(() => useMunitionsStockpile());
    expect(result.current.entries[0].initial_ammo).toBe(6);
    rows = [{ asset_id: 'L1', capabilities: [{ capability_id: 'c' }] }];
    rerender();
    expect(result.current.entries[0]).toMatchObject({ current_ammo: null, expended: null, initial_ammo: 6 });
  });
});

describe('stockpile rollups leave nulls out of totals', () => {
  const e = (cur: number | null, init: number, exp: number | null) => ({
    launcher_asset_id: 'L', capability_id: 'c', munition_type: 'T',
    current_ammo: cur, initial_ammo: init, expended: exp,
  });

  it('sums only known values', () => {
    const [row] = rollupByType([e(3, 4, 1), e(null, 0, null)]);
    expect(row).toMatchObject({ available: 3, expended: 1, initial: 4, launcher_count: 2 });
  });

  it('is null, not 0, when every value is null', () => {
    const byType = rollupByType([e(null, 0, null)]);
    expect(byType[0].available).toBeNull();
    expect(byType[0].expended).toBeNull();
    expect(totalsOf(byType)).toEqual({ available: null, expended: null, initial: 0 });
  });

  it('keeps a real 0 total as 0', () => {
    expect(totalsOf(rollupByType([e(0, 4, 4)]))).toEqual({ available: 0, expended: 4, initial: 4 });
  });
});
