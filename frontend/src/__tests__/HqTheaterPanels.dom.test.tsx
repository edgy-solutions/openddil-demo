// @vitest-environment jsdom
// The three HQ theater rollup panels, rendered alone: loading says loading, a
// theater where no region gave the panel anything says so, and an answer with
// no region still reads "Awaiting first emission".
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
// HqApp's three.js children are not under test; importing them prints a
// "multiple instances of Three.js" warning.
vi.mock('../components/hq/HqDigitalTwin', () => ({ default: () => null }));
vi.mock('../components/hq/TheaterReadinessPosture', () => ({ default: () => null }));
import { FleetReadiness, TopFactorsTheater, WearTrendsTheater } from '../HqApp';
import { REGION_NONE_READABLE, REGION_READ_LOADING, type PanelRead } from '../lib/regionFormat';
import type {
  RegionFleetEntry, RegionTopFactorsEntry, RegionWearTrendsEntry,
} from '../lib/regionReads';

afterEach(cleanup);

const MARKS = { observed_at: null, merged_lossy: false, rows_left_out: 0 };
const read = (over: Partial<PanelRead> = {}): PanelRead => ({
  absent: false, isError: false, isLoading: false, rowsLeftOut: 0, data: [], ...over,
});
const AWAITING = 'Awaiting first emission';

const fleetNull = (id: string): RegionFleetEntry => ({
  region_id: id, nominal: null, degraded: null, critical: null, non_operational: null,
  destroyed: null, deactivated: null, removed: null, asset_count: null, ...MARKS, partial_count: 0,
});
const fleetOk = (id: string): RegionFleetEntry => ({
  ...fleetNull(id), nominal: 4, degraded: 3, critical: 2, non_operational: 1,
  destroyed: 0, deactivated: 0, removed: 0, asset_count: 10, partial_count: 1,
});
const factorsNull = (id: string): RegionTopFactorsEntry =>
  ({ region_id: id, factors: null, ...MARKS, partial_count: 0 });
const factorsOk = (id: string): RegionTopFactorsEntry => ({
  region_id: id, ...MARKS, partial_count: 1,
  factors: [{ factor_id: 'factor-x', count: 5, severity_breakdown: null }],
});
const wearNull = (id: string): RegionWearTrendsEntry =>
  ({ region_id: id, components: null, ...MARKS, partial_count: 0 });
const wearOk = (id: string): RegionWearTrendsEntry => ({
  region_id: id, ...MARKS, partial_count: 1,
  components: [{ component_id: 'comp-x', unit: 'hours', mean_rul_remaining: 8, asset_count: 2 }],
});

// One case table for the three panels.
const PANELS = [
  {
    name: 'fleet', loading: 'hq-fleet-loading', none: 'hq-fleet-none-readable',
    without: 'hq-fleet-regions-without', figures: 'total assets',
    mount: (data: RegionFleetEntry[], r: PanelRead) =>
      render(<FleetReadiness fleetSummary={data} read={r} />),
    nullRegion: fleetNull, okRegion: fleetOk,
  },
  {
    name: 'factors', loading: 'hq-factors-loading', none: 'hq-factors-none-readable',
    without: 'hq-factors-regions-without', figures: 'factor-x',
    mount: (data: RegionTopFactorsEntry[], r: PanelRead) =>
      render(<TopFactorsTheater topFactors={data} read={r} />),
    nullRegion: factorsNull, okRegion: factorsOk,
  },
  {
    name: 'wear', loading: 'hq-wear-loading', none: 'hq-wear-none-readable',
    without: 'hq-wear-regions-without', figures: 'comp-x',
    mount: (data: RegionWearTrendsEntry[], r: PanelRead) =>
      render(<WearTrendsTheater wearTrends={data} read={r} />),
    nullRegion: wearNull, okRegion: wearOk,
  },
] as const;

describe.each(PANELS)('HQ theater $name panel', (p) => {
  // The case table's union of entry types is wider than each mount takes.
  const mount = p.mount as (data: unknown[], r: PanelRead) => ReturnType<typeof render>;
  const nullRegion = p.nullRegion as (id: string) => unknown;
  const okRegion = p.okRegion as (id: string) => unknown;

  it('says loading before the first answer', () => {
    const { container } = mount([], read({ isLoading: true }));
    expect(screen.getByTestId(p.loading).textContent).toBe(REGION_READ_LOADING);
    expect(container.textContent).not.toContain(AWAITING);
  });

  it('two regions that are both null for the panel say none could be read', () => {
    const data = [nullRegion('region-a'), nullRegion('region-b')];
    const { container } = mount(data, read({ data: data as { rows_left_out: number }[] }));
    expect(screen.getByTestId(p.none).textContent).toBe(REGION_NONE_READABLE);
    expect(screen.getByTestId(p.without).textContent).toContain('2 region(s) with no readable rows');
    expect(container.textContent).not.toContain(AWAITING);
  });

  it('one null region and one readable region show the figures and count 1', () => {
    const data = [nullRegion('region-a'), okRegion('region-b')];
    const { container } = mount(data, read({ data: data as { rows_left_out: number }[] }));
    expect(screen.queryByTestId(p.none)).toBeNull();
    expect(container.textContent).toContain(p.figures);
    expect(screen.getByTestId(p.without).textContent).toContain('1 region(s) with no readable rows');
  });

  it('an answer with no region still reads "Awaiting first emission"', () => {
    const { container } = mount([], read());
    expect(container.textContent).toContain(AWAITING);
    expect(screen.queryByTestId(p.none)).toBeNull();
    expect(screen.queryByTestId(p.loading)).toBeNull();
  });
});
