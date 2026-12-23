// @vitest-environment jsdom
// RegionFleetSummary — element band columns from window rollups, and the
// pure per-region summing they rest on.
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { vi } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import type { ComponentProps } from 'react';
import type { TelemetryWindows } from '../../../hooks/useTelemetryWindows';

let WINDOWS: TelemetryWindows[] = [];
let FLEET: { region_id: string | null; posture_status: string }[] = [];
const region = (id: string) => ({
  region_id: id, nominal: 1, degraded: 0, critical: 0, non_operational: 0,
  destroyed: 0, deactivated: 0, removed: 0, asset_count: 1,
  observed_at: new Date().toISOString(),
  merged_lossy: false, partial_count: 1, rows_left_out: 0,
});
// What useRegionFleetSummary answers; a case replaces it.
const NONE = {
  nominal: null, degraded: null, critical: null, non_operational: null,
  destroyed: null, deactivated: null, removed: null, asset_count: null,
};
let ROLLUP: Record<string, unknown> = {};
const rollupDefault = () => ({
  data: [region('region-east'), region('region-west')],
  isLoading: false, isError: false, absent: false, rowsLeftOut: 0,
});

const readNow = () => ({ ...rollupDefault(), ...ROLLUP }) as unknown as ComponentProps<typeof RegionFleetSummary>['read'];
const hookCalls = vi.fn();
vi.mock('../../../hooks', () => ({
  useRegionFleetSummary: () => { hookCalls(); return { ...rollupDefault(), ...ROLLUP }; },
  useAllTelemetryWindows: () => ({ data: WINDOWS, isLoading: false }),
  useFleetAssets: () => ({ data: FLEET, isLoading: false }),
}));

import RegionFleetSummary from '../RegionFleetSummary';
import { REGION_READ_LOADING } from '../../../lib/regionFormat';
import { elementCountsByRegion } from '../../../hooks/useTelemetryWindows';

const win = (
  region_id: string | null,
  element_rollup: Record<string, unknown> | null,
): TelemetryWindows =>
  ({ asset_id: 'a', edge_id: 'e', region_id, element_rollup }) as unknown as TelemetryWindows;

describe('elementCountsByRegion', () => {
  it('sums per region, zeroes absent keys, parses strings, buckets null region, skips no-rollup rows', () => {
    const m = elementCountsByRegion([
      win('region-east', { element_count: 4, critical_count: 1, degraded_count: 2 }),
      win('region-east', { element_count: '3', critical_count: '2' }),
      win('region-west', {}),
      win(null, { element_count: 5, critical_count: 5, degraded_count: 1 }),
      win('region-west', null),
    ]);
    expect(m.get('region-east')).toEqual({ critical: 3, degraded: 2, elements: 7, rollups: 2 });
    expect(m.get('region-west')).toEqual({ critical: 0, degraded: 0, elements: 0, rollups: 1 });
    expect(m.get('')).toEqual({ critical: 5, degraded: 1, elements: 5, rollups: 1 });
    expect(m.size).toBe(3);
  });
});

describe('RegionFleetSummary element columns', () => {
  const cell = (html: string, id: string) =>
    new RegExp(`data-testid="${id}"[^>]*>([^<]*)<`).exec(html)?.[1];

  it('shows summed counts for a region with rollups and an em dash without', () => {
    WINDOWS = [
      win('region-east', { critical_count: 2, degraded_count: 1 }),
      win('region-east', { critical_count: 1 }),
    ];
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(cell(html, 'region-elements-critical-region-east')).toBe('3');
    expect(cell(html, 'region-elements-degraded-region-east')).toBe('1');
    expect(cell(html, 'region-elements-critical-region-west')).toBe('—');
    expect(cell(html, 'region-elements-degraded-region-west')).toBe('—');
    expect(html).not.toContain('region-elements-unattributed');
  });

  it('shows the unattributed footer only when a rollup has no region', () => {
    WINDOWS = [win(null, { critical_count: 1 }), win(null, { critical_count: 1 })];
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(html).toContain('region-elements-unattributed');
    expect(html).toContain('2 element rollup(s) without a region');
  });

  it('counts posture per region from the asset rows and shows a dash for a region with none', () => {
    FLEET = [
      { region_id: 'region-east', posture_status: 'emplaced' },
      { region_id: 'region-east', posture_status: 'emplaced' },
      { region_id: 'region-east', posture_status: 'moving' },
    ];
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(cell(html, 'region-posture-emplaced-region-east')).toBe('2');
    expect(cell(html, 'region-posture-moving-region-east')).toBe('1');
    expect(cell(html, 'region-posture-emplacing-region-east')).toBe('0');
    expect(cell(html, 'region-posture-emplaced-region-west')).toBe('—');
    expect(cell(html, 'region-posture-march_ordered-region-west')).toBe('—');
  });
});

describe('RegionFleetSummary unknown figures', () => {
  const row = (html: string, id: string) =>
    new RegExp(`<tr[^>]*>(?:(?!</tr>).)*${id}(?:(?!</tr>).)*</tr>`).exec(html)?.[0] ?? '';
  const countCells = (tr: string) =>
    Array.from(tr.matchAll(/<td class="py-1 pl-3 text-right[^"]*">([^<]*)<\/td>/g), (m) => m[1]);

  it('a region with partial_count 0 shows dashes and "no readable rows", no zeros', () => {
    ROLLUP = {
      data: [{ ...region('region-east'), ...NONE, partial_count: 0, observed_at: null }],
    };
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    const tr = row(html, 'region-east');
    expect(tr).toContain('no readable rows');
    // The eight rollup counts are dashes; the remaining cells are the element
    // and posture columns, which are dashes here too (no rows for them).
    expect(countCells(tr).every((c) => c === '—')).toBe(true);
    expect(countCells(tr).some((c) => /^\d/.test(c))).toBe(false);
  });

  it('a region with readable rows has no "no readable rows" note', () => {
    ROLLUP = {};
    expect(renderToStaticMarkup(<RegionFleetSummary read={readNow()} />)).not.toContain('no readable rows');
  });

  it('says each left-out row once: under its region, and the rest apart', () => {
    ROLLUP = { rowsLeftOut: 3, data: [{ ...region('region-east'), rows_left_out: 3 }] };
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(html).toContain('data-testid="region-rows-left-out-region-east"');
    expect(html).not.toContain('data-testid="region-fleet-summary-rows-no-region"');
    expect(html.split('could not be read')).toHaveLength(2);
    // Four in all, three on the region: one names no region.
    ROLLUP = { rowsLeftOut: 4, data: [{ ...region('region-east'), rows_left_out: 3 }] };
    const more = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(more).toContain('data-testid="region-fleet-summary-rows-no-region"');
    expect(more).toContain('1 row(s) could not be read and name no region; they are in no region&#x27;s figures');
    expect(more).toContain('3 row(s) could not be read and are not in these figures');
    ROLLUP = {};
    const quiet = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(quiet).not.toContain('could not be read');
  });

  it('absent, error and no row yet each read differently', () => {
    ROLLUP = { data: [], absent: true };
    const absent = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(absent).toContain('Region rollup not offered here');
    expect(absent).not.toContain('Awaiting first emission');
    expect(absent).not.toContain('Region rollup unavailable');
    ROLLUP = { data: [] };
    expect(renderToStaticMarkup(<RegionFleetSummary read={readNow()} />)).toContain('Awaiting first emission');
    ROLLUP = { data: [], isError: true };
    const err = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(err).toContain('Region rollup unavailable');
    expect(err).not.toContain('Awaiting first emission');
    ROLLUP = {};
  });
});

describe('RegionFleetSummary loading', () => {
  it('before the first answer it says loading, and does not mention a shape', () => {
    ROLLUP = { data: [], isLoading: true };
    const html = renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(html).toContain('data-testid="region-fleet-summary-loading"');
    expect(html).toContain(REGION_READ_LOADING);
    expect(html).not.toContain('syncing region shape');
    expect(html).not.toContain('Awaiting first emission');
    ROLLUP = {};
  });
});

describe('RegionFleetSummary takes its read from the screen', () => {
  it('does not call useRegionFleetSummary when it renders with a read', () => {
    hookCalls.mockClear();
    renderToStaticMarkup(<RegionFleetSummary read={readNow()} />);
    expect(hookCalls).not.toHaveBeenCalled();
  });

  // HqApp pulls in the whole data layer, so it is not mounted here: a source
  // check that the panel starts no poll and the screen starts one.
  it('the panel source does not call the hook; HqApp calls it once and passes it down', () => {
    const dir = path.join(__dirname, '..', '..', '..');
    const panel = fs.readFileSync(path.join(dir, 'components', 'hq', 'RegionFleetSummary.tsx'), 'utf8');
    const app = fs.readFileSync(path.join(dir, 'HqApp.tsx'), 'utf8');
    expect(panel).not.toMatch(/useRegionFleetSummary\s*\(/);
    expect(panel).not.toMatch(/import\s*\{[^}]*\buseRegionFleetSummary\b/);
    expect(app.match(/useRegionFleetSummary\(\)/g)).toHaveLength(1);
    expect(app).toContain('<RegionFleetSummary read={regionFleet} />');
  });
});
