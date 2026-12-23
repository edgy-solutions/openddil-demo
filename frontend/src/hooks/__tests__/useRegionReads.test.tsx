// @vitest-environment jsdom
// The three region hooks poll their loader every 15 s, map the three result
// kinds, and set no state after unmount.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

vi.mock('../../lib/regionReads', () => ({
  loadRegionFleetSummary: vi.fn(),
  loadRegionTopFactors: vi.fn(),
  loadRegionWearTrends: vi.fn(),
}));
import {
  loadRegionFleetSummary, loadRegionTopFactors, loadRegionWearTrends,
} from '../../lib/regionReads';
import { useRegionFleetSummary } from '../useRegionFleetSummary';
import { useRegionTopFactors } from '../useRegionTopFactors';
import { useRegionWearTrends } from '../useRegionWearTrends';

const fleet = vi.mocked(loadRegionFleetSummary);
const factors = vi.mocked(loadRegionTopFactors);
const wear = vi.mocked(loadRegionWearTrends);

const marks = { observed_at: null, merged_lossy: false, partial_count: 1, rows_left_out: 0 };
const FLEET_ENTRY = {
  region_id: 'r', nominal: 1, degraded: 0, critical: 0, non_operational: 0,
  destroyed: 0, deactivated: 0, removed: 0, asset_count: 1, ...marks,
};
const FACTOR_ENTRY = { region_id: 'r', factors: null, ...marks, partial_count: 0 };
const WEAR_ENTRY = { region_id: 'r', components: null, ...marks, partial_count: 0 };

const settle = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2030-01-01T00:00:00Z'));
  for (const m of [fleet, factors, wear]) m.mockReset();
});
afterEach(() => { vi.useRealTimers(); });

describe('polling', () => {
  it.each([
    ['fleet', fleet, () => useRegionFleetSummary(), { kind: 'ok', regions: [FLEET_ENTRY], rowsLeftOut: 0 }],
    ['top factors', factors, () => useRegionTopFactors(),
      { kind: 'ok', regions: [FACTOR_ENTRY], rowsLeftOut: 0, factorsMayBeCut: true }],
    ['wear', wear, () => useRegionWearTrends(), { kind: 'ok', regions: [WEAR_ENTRY], rowsLeftOut: 0 }],
  ] as const)('%s: first call at once, a second after 15 s, none after unmount', async (_n, loader, hook, answer) => {
    (loader as unknown as ReturnType<typeof vi.fn>).mockResolvedValue(answer);
    const { unmount } = renderHook(hook as () => unknown);
    expect(loader).toHaveBeenCalledTimes(1);
    await settle(14_999);
    expect(loader).toHaveBeenCalledTimes(1);
    await settle(1);
    expect(loader).toHaveBeenCalledTimes(2);
    unmount();
    await settle(60_000);
    expect(loader).toHaveBeenCalledTimes(2);
  });

  it('drops an answer that arrives after unmount', async () => {
    let resolve: (v: Awaited<ReturnType<typeof loadRegionFleetSummary>>) => void = () => {};
    fleet.mockReturnValue(new Promise((r) => { resolve = r; }));
    const err = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { result, unmount } = renderHook(() => useRegionFleetSummary());
    unmount();
    await act(async () => { resolve({ kind: 'ok', regions: [FLEET_ENTRY], rowsLeftOut: 0 }); });
    expect(result.current.data).toEqual([]);
    expect(err).not.toHaveBeenCalled();
    err.mockRestore();
  });
});

describe('result kinds', () => {
  it('ok: the regions, the time of the answer, rowsLeftOut', async () => {
    fleet.mockResolvedValue({ kind: 'ok', regions: [FLEET_ENTRY], rowsLeftOut: 3 });
    const { result } = renderHook(() => useRegionFleetSummary());
    expect(result.current.isLoading).toBe(true);
    await settle();
    expect(result.current).toMatchObject({
      data: [FLEET_ENTRY], isLoading: false, isError: false, absent: false, rowsLeftOut: 3,
      lastSyncedAt: new Date('2030-01-01T00:00:00Z').getTime(),
    });
  });

  it('top factors ok carries factorsMayBeCut', async () => {
    factors.mockResolvedValue({ kind: 'ok', regions: [FACTOR_ENTRY], rowsLeftOut: 0, factorsMayBeCut: true });
    const { result } = renderHook(() => useRegionTopFactors());
    expect(result.current.factorsMayBeCut).toBe(false);
    await settle();
    expect(result.current.factorsMayBeCut).toBe(true);
  });

  it('error: isError, and the figures of an earlier answer are gone', async () => {
    wear.mockResolvedValueOnce({ kind: 'ok', regions: [WEAR_ENTRY], rowsLeftOut: 1 });
    wear.mockResolvedValueOnce({ kind: 'error', message: 'boom' });
    const { result } = renderHook(() => useRegionWearTrends());
    await settle();
    expect(result.current.data).toHaveLength(1);
    await settle(15_000);
    expect(result.current).toMatchObject({ data: [], isError: true, absent: false, rowsLeftOut: 0, isLoading: false });
  });

  it('absent: absent, not an error, no data', async () => {
    fleet.mockResolvedValue({ kind: 'absent' });
    const { result } = renderHook(() => useRegionFleetSummary());
    await settle();
    expect(result.current).toMatchObject({ data: [], isError: false, absent: true, isLoading: false });
  });
});
