// @vitest-environment jsdom
// useMunitionsStockpile -- a missing ammo reading is null, never an empty store.
import { describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

let rows: unknown[] = [];
vi.mock('../useCapabilityState', () => ({
  useAllCapabilityState: () => ({ data: rows, isLoading: false, isError: false }),
}));

import { readAmmo, rollupByType, totalsOf, useMunitionsStockpile } from '../useMunitionsStockpile';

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
    expect(e.map((x) => x.initial_ammo)).toEqual([null, null, null, null, null, null]);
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

describe('useMunitionsStockpile initial ammo', () => {
  it('is null for a store never read, and keeps the max for a store read then lost', () => {
    rows = [{ asset_id: 'L1', capabilities: [{ capability_id: 'a', ammo: 6 }, { capability_id: 'b' }] }];
    const { result, rerender } = renderHook(() => useMunitionsStockpile());
    expect(result.current.entries.map((x) => x.initial_ammo)).toEqual([6, null]);
    rows = [{ asset_id: 'L1', capabilities: [{ capability_id: 'a' }, { capability_id: 'b' }] }];
    rerender();
    expect(result.current.entries.map((x) => x.initial_ammo)).toEqual([6, null]);
  });

  it('rolls initial up from the known stores, null when none is known', () => {
    const mk = (init: number | null) => ({
      launcher_asset_id: 'L', capability_id: 'c', munition_type: 'T',
      current_ammo: null, initial_ammo: init, expended: null,
    });
    expect(rollupByType([mk(4), mk(null)])[0].initial).toBe(4);
    const unknown = rollupByType([mk(null)]);
    expect(unknown[0].initial).toBeNull();
    expect(totalsOf(unknown).initial).toBeNull();
  });
});

describe('stockpile rollups leave nulls out of totals', () => {
  const e = (cur: number | null, init: number | null, exp: number | null) => ({
    launcher_asset_id: 'L', capability_id: 'c', munition_type: 'T',
    current_ammo: cur, initial_ammo: init, expended: exp,
  });

  it('sums only known values', () => {
    const [row] = rollupByType([e(3, 4, 1), e(null, null, null)]);
    expect(row).toMatchObject({ available: 3, expended: 1, initial: 4, launcher_count: 2 });
  });

  it('is null, not 0, when every value is null', () => {
    const byType = rollupByType([e(null, null, null)]);
    expect(byType[0].available).toBeNull();
    expect(byType[0].expended).toBeNull();
    expect(totalsOf(byType)).toEqual({ available: null, expended: null, initial: null });
  });

  it('keeps a real 0 total as 0', () => {
    expect(totalsOf(rollupByType([e(0, 4, 4)]))).toEqual({ available: 0, expended: 4, initial: 4 });
  });
});

describe('readAmmo', () => {
  it('accepts finite numbers and numeric strings only', () => {
    expect(readAmmo(0)).toBe(0);
    expect(readAmmo(4)).toBe(4);
    expect(readAmmo('4')).toBe(4);
    expect(readAmmo(' 4 ')).toBe(4);
  });

  it('is null for booleans, arrays, objects, blank, non-numeric and NaN', () => {
    for (const raw of [true, false, [], {}, '', '  ', 'abc', NaN, Infinity]) {
      expect(readAmmo(raw)).toBeNull();
    }
  });
});
