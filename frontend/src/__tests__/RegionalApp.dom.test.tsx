// @vitest-environment jsdom
// Mounts the real RegionalApp so the reports pane in its right-hand column is
// covered. Mocked: useSession and useLinkControl (each would otherwise fetch
// from a gateway), and useShape from the Electric client (the one read path
// under every fleet/rollup/launch hook; it would open a live sync). The
// reports fetch is stubbed as in ReportsPane.dom.test.tsx. Stubbed child:
// RegionalSustainmentPosture (a three.js canvas; jsdom has no ResizeObserver or
// WebGL). Everything else renders for real. useShape answers per table from
// h.rows (empty unless a case fills it). Synthetic ids only.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import RegionalApp from '../RegionalApp';
import { REGION_READ_LOADING } from '../lib/regionFormat';
import { __setReportsForTest } from '../deployment';
import type { Session } from '../hooks/useSession';
import type { UseLinkControlResult } from '../hooks/useLinkControl';

const h = vi.hoisted(() => ({
  role: 'observer',
  // Fixture rows by Postgres table, as the Electric client returns them. Empty
  // by default, so a table nobody filled answers [] as it always did.
  rows: {} as Record<string, Record<string, unknown>[]>,
  // What the three combined region reads answer: a status, and a body for 200.
  region: {} as Record<string, { status: number; body?: unknown }>,
}));

vi.mock('../hooks/useSession', async (orig) => {
  const real = await orig<typeof import('../hooks/useSession')>();
  const session = (): Session => ({
    authenticated: true, subject: 'user-a1', username: 'user-a1', name: 'User A1',
    nations: [], nationRegistry: [], role: h.role, mayResolveDiscrepancy: false,
    policyVersion: null, authDisabled: false, expiresAt: null, sessionError: null,
  });
  return { ...real, useSession: session };
});

vi.mock('../hooks/useLinkControl', () => ({
  useLinkControl: (): UseLinkControlResult => ({
    status: 'off', uplink: null, children: [], set: () => {}, setToxics: () => {},
  }),
}));

vi.mock('@electric-sql/react', () => ({
  useShape: (opts?: { params?: { table?: string } }) => ({
    data: h.rows[opts?.params?.table ?? ''] ?? [],
    isLoading: false, isError: false, error: undefined,
  }),
}));

vi.mock('../components/regional/RegionalSustainmentPosture', () => ({
  default: () => <div data-testid="stub-regional-sustainment-posture" />,
}));

// The region reads answer from h.region (an empty list unless a case fills
// it); every other read gets the reports body.
function stubFetch() {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (typeof url === 'string' && url.startsWith('/region/')) {
      const a = h.region[url];
      if (a) return new Response(JSON.stringify(a.body ?? {}), { status: a.status });
      const body = url === '/region/top-factors'
        ? { regions: [], rows_left_out: 0, factors_may_be_cut: true }
        : { regions: [], rows_left_out: 0 };
      return new Response(JSON.stringify(body), { status: 200 });
    }
    return new Response(JSON.stringify({ reports: [], unmatched_ledger: [] }), { status: 200 });
  }));
}

const NOTE = "Until closed episodes are carried up, this region's reports show only its own.";

const REGION = 'region-t1';
const ASSET = 'asset-t1';
const CALLSIGN = 'TESTCALL-1';
const ASSET_ROWS = {
  telemetry_latest_state: [{
    asset_id: ASSET, platform_variant: 'T1_Platform', callsign: CALLSIGN,
    region_id: REGION, edge_id: 'edge-t1', schema_revision: 1,
  }],
  asset_logistics_status: [{ asset_id: ASSET, overall_severity: 'LOGISTICS_SEVERITY_NOMINAL' }],
};

beforeEach(() => {
  h.role = 'observer';
  h.rows = {};
  h.region = {};
  stubFetch();
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  __setReportsForTest(undefined);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('RegionalApp reports pane', () => {
  it('mounts the pane in the right-hand column with the region note once', async () => {
    render(<RegionalApp />);
    const pane = await screen.findByTestId('reports-pane');
    expect(pane).toBeTruthy();
    const column = pane.closest('div.col-span-1');
    expect(column).not.toBeNull();
    const notes = within(column as HTMLElement).getAllByTestId('reports-region-note');
    expect(notes).toHaveLength(1);
    expect(notes[0].textContent).toBe(NOTE);
    expect(screen.getAllByTestId('reports-region-note')).toHaveLength(1);
  });

  it('drops the note, keeps the pane, when closed episodes are carried up', async () => {
    __setReportsForTest({ closesCarriedUp: true });
    render(<RegionalApp />);
    expect(await screen.findByTestId('reports-pane')).toBeTruthy();
    expect(screen.queryByTestId('reports-region-note')).toBeNull();
  });

  it.each([['supervisor', 2], ['maintainer', 1]])('renders the pane and one note as %s (%i lists)', async (role, lists) => {
    h.role = role as string;
    render(<RegionalApp />);
    expect(await screen.findAllByTestId('reports-pane')).toHaveLength(lists as number);
    expect(screen.getAllByTestId('reports-region-note')).toHaveLength(1);
  });
});

describe('RegionalApp with an asset selected', () => {
  beforeEach(() => { h.rows = ASSET_ROWS; });
  const assetButton = () => screen.queryAllByTitle(ASSET);

  it('lists the asset beside the reports pane and the note', async () => {
    render(<RegionalApp />);
    expect(await screen.findByTestId('reports-pane')).toBeTruthy();
    const buttons = assetButton();
    expect(buttons).toHaveLength(1);
    expect(buttons[0].tagName).toBe('BUTTON');
    expect(buttons[0].textContent).toContain(CALLSIGN);
    expect(screen.getAllByTestId('reports-region-note')).toHaveLength(1);
  });

  it('opens the deep dive on click and takes the column over', async () => {
    render(<RegionalApp />);
    await screen.findByTestId('reports-pane');
    fireEvent.click(assetButton()[0]);
    expect(await screen.findByText(/DEEP DIVE/)).toBeTruthy();
    expect(screen.getByRole('heading', { name: CALLSIGN })).toBeTruthy();
    expect(screen.getByRole('button', { name: /CLOSE/ })).toBeTruthy();
    expect(screen.queryAllByTestId('reports-pane')).toHaveLength(0);
    expect(screen.queryAllByTestId('reports-region-note')).toHaveLength(0);
    expect(assetButton()).toHaveLength(0);
  });

  it('brings the column back on close', async () => {
    render(<RegionalApp />);
    await screen.findByTestId('reports-pane');
    fireEvent.click(assetButton()[0]);
    fireEvent.click(await screen.findByRole('button', { name: /CLOSE/ }));
    expect(await screen.findAllByTestId('reports-pane')).toHaveLength(1);
    expect(screen.getAllByTestId('reports-region-note')).toHaveLength(1);
    expect(assetButton()).toHaveLength(1);
    expect(screen.queryByText(/DEEP DIVE/)).toBeNull();
  });

  it.each([['supervisor', 2], ['maintainer', 1]])('removes all %s panes (%i) when selected', async (role, lists) => {
    h.role = role as string;
    render(<RegionalApp />);
    expect(await screen.findAllByTestId('reports-pane')).toHaveLength(lists as number);
    fireEvent.click(assetButton()[0]);
    expect(await screen.findByText(/DEEP DIVE/)).toBeTruthy();
    expect(screen.queryAllByTestId('reports-pane')).toHaveLength(0);
    expect(screen.queryAllByTestId('reports-region-note')).toHaveLength(0);
  });
});

// --- the three region panels read the gateway's combined routes -------------

const MARKS = { observed_at: null, merged_lossy: false, partial_count: 1, rows_left_out: 0 };
const FLEET_ENTRY = {
  region_id: REGION, nominal: 7, degraded: 5, critical: 3, non_operational: 2,
  destroyed: 0, deactivated: 0, removed: 0, asset_count: 17, ...MARKS,
};
const NO_ROWS_FLEET = {
  ...FLEET_ENTRY, nominal: null, degraded: null, critical: null, non_operational: null,
  destroyed: null, deactivated: null, removed: null, asset_count: null,
  partial_count: 0, rows_left_out: 2,
};
const ok = (regions: unknown[], rows_left_out = 0, extra: object = {}) =>
  ({ status: 200, body: { regions, rows_left_out, ...extra } });

describe('RegionalApp region panels', () => {
  // The region is chosen from the fleet-summary read; give it the asset rows
  // too so the panels are in the scoped view.
  beforeEach(() => { h.rows = ASSET_ROWS; });
  const panel = async (title: RegExp) =>
    (await screen.findByRole('heading', { name: title })).closest('.panel') as HTMLElement;

  it('shows the figures of a region that has readable rows', async () => {
    h.region['/region/fleet-summary'] = ok([FLEET_ENTRY]);
    render(<RegionalApp />);
    const p = await panel(/Fleet Severity/);
    await within(p).findByText('17');
    expect(within(p).queryByTestId('region-fleet-no-rows')).toBeNull();
    expect(within(p).queryByTestId('region-fleet-rows-no-region')).toBeNull();
    expect(within(p).queryByTestId('region-fleet-row-left-out')).toBeNull();
  });

  it('a region with partial_count 0 shows dashes and "no readable rows", not zeros', async () => {
    h.region['/region/fleet-summary'] = ok([NO_ROWS_FLEET], 2);
    h.region['/region/top-factors'] = ok(
      [{ region_id: REGION, factors: null, ...MARKS, partial_count: 0, rows_left_out: 1 }], 1,
      { factors_may_be_cut: true });
    h.region['/region/wear-trends'] = ok(
      [{ region_id: REGION, components: null, ...MARKS, partial_count: 0, rows_left_out: 1 }], 1);
    render(<RegionalApp />);
    const fleet = await panel(/Fleet Severity/);
    const note = await within(fleet).findByTestId('region-fleet-no-rows');
    expect(note.textContent).toBe('no readable rows');
    // The region figures are the rows above the posture block.
    const figures = fleet.querySelector('.space-y-1.text-xs') as HTMLElement;
    const values = Array.from(figures.querySelectorAll('.flex.justify-between > span:last-child'))
      .map((e) => e.textContent);
    expect(values).toEqual(['—', '—', '—', '—', '—']);
    expect((await within(await panel(/Top Constraining/)).findByTestId('region-factors-no-rows')).textContent)
      .toContain('no readable rows');
    expect((await within(await panel(/Wear Trends/)).findByTestId('region-wear-no-rows')).textContent)
      .toContain('no readable rows');
  });

  it('says each left-out row once: the region\'s own under its figures, and not again for the panel', async () => {
    // The answer's count (2) is the region's two rows, so nothing is left to
    // say for the panel. Before, both notes showed "2 row(s) ...", which read
    // as four.
    h.region['/region/fleet-summary'] = ok([{ ...FLEET_ENTRY, rows_left_out: 2 }], 2);
    render(<RegionalApp />);
    const p = await panel(/Fleet Severity/);
    expect((await within(p).findByTestId('region-fleet-row-left-out')).textContent)
      .toBe('2 row(s) could not be read and are not in these figures');
    expect(within(p).queryByTestId('region-fleet-rows-no-region')).toBeNull();
    expect(p.textContent!.split('could not be read')).toHaveLength(2);
    cleanup();
    h.region['/region/fleet-summary'] = ok([FLEET_ENTRY], 0);
    render(<RegionalApp />);
    const p2 = await panel(/Fleet Severity/);
    await within(p2).findByText('17');
    expect(p2.textContent).not.toContain('could not be read');
  });

  it('says the rows that name no region apart, with their own wording', async () => {
    // Five left out in all: two on this region, three whose region could not
    // be read. Those three are on no entry and may belong anywhere.
    h.region['/region/fleet-summary'] = ok([{ ...FLEET_ENTRY, rows_left_out: 2 }], 5);
    render(<RegionalApp />);
    const p = await panel(/Fleet Severity/);
    expect((await within(p).findByTestId('region-fleet-rows-no-region')).textContent)
      .toBe("3 row(s) could not be read and name no region; they are in no region's figures");
    expect(within(p).getByTestId('region-fleet-row-left-out').textContent)
      .toBe('2 row(s) could not be read and are not in these figures');
  });

  it('wear: a null mean shows a dash; a null unit says so; both stay separate lines', async () => {
    h.region['/region/wear-trends'] = ok([{
      region_id: REGION, ...MARKS,
      components: [
        { component_id: 'comp-x', unit: null, mean_rul_remaining: null, asset_count: 2 },
        { component_id: 'comp-x', unit: 'hours', mean_rul_remaining: 4.25, asset_count: 3 },
      ],
    }]);
    render(<RegionalApp />);
    const p = await panel(/Wear Trends/);
    const lines = await within(p).findAllByText(/comp-x/);
    expect(lines).toHaveLength(2);
    expect(p.textContent).toContain('mean RUL —');
    expect(p.textContent).toContain('mean RUL 4.3');
    expect(p.textContent).toContain('(hours)');
    expect(p.textContent).toContain('(unit not stated)');
    expect(p.textContent).not.toContain('(null)');
  });

  it('top factors: a null breakdown still shows the count', async () => {
    h.region['/region/top-factors'] = ok([{
      region_id: REGION, ...MARKS,
      factors: [{ factor_id: 'factor-x', count: 4, severity_breakdown: null }],
    }], 0, { factors_may_be_cut: true });
    render(<RegionalApp />);
    const p = await panel(/Top Constraining/);
    await within(p).findByText('factor-x');
    expect(p.textContent).toContain('4 assets');
  });

  it('absent, error and no row yet each read differently', async () => {
    // A refused or missing route is not "awaiting": nothing is on its way.
    h.region['/region/fleet-summary'] = { status: 404 };
    render(<RegionalApp />);
    const p = await panel(/Fleet Severity/);
    expect((await within(p).findByTestId('region-fleet-absent')).textContent)
      .toBe('Region rollup not offered here');
    expect(p.textContent).not.toContain('unavailable');
    expect(p.textContent).not.toContain('Awaiting first emission');
    cleanup();
    h.region['/region/fleet-summary'] = { status: 500 };
    render(<RegionalApp />);
    const p2 = await panel(/Fleet Severity/);
    expect((await within(p2).findByTestId('region-fleet-error')).textContent).toBe('Region rollup unavailable');
    expect(p2.textContent).not.toContain('Awaiting first emission');
  });

  it.each([
    [/Fleet Severity/, 'region-fleet-loading'],
    [/Top Constraining Factors/, 'region-factors-loading'],
    [/Wear Trends/, 'region-wear-loading'],
  ])('before the first answer, %s says loading, not "Awaiting first emission"', async (title, id) => {
    // The three region reads never answer.
    vi.stubGlobal('fetch', vi.fn((url: string) => (
      url.startsWith('/region/')
        ? new Promise<Response>(() => {})
        : Promise.resolve(new Response(JSON.stringify({ reports: [], unmatched_ledger: [] }), { status: 200 }))
    )));
    render(<RegionalApp />);
    const p = await panel(title);
    expect(within(p).getByTestId(id).textContent).toBe(REGION_READ_LOADING);
    expect(p.textContent).not.toContain('Awaiting first emission');
  });
});
