// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { SourcesPaneView } from '../SourcesPane';
import type { Band, DeclaredRecord, SourcesBody } from '../../lib/sources';

const body = (
  o: Band | null, d: Band | null, v: Band | null,
  over: {
    silent?: boolean; noCm?: boolean; noLogi?: boolean; disc?: boolean;
    declaration?: DeclaredRecord['declaration'];
  } = {},
): SourcesBody => ({
  asset_id: 'dis:1:1:1010',
  platform_variant: 'MRAD_Sensor',
  served_at: '2026-10-29T12:00:00Z',
  sources: {
    observed: {
      record: { operational_status: 'operational', health_state: 'HEALTHY',
                reporting_status: over.silent ? 'not_reporting' : 'reporting',
                last_sample_at: '2026-10-29T11:00:00Z' },
      band: o, tier: 'edge-01', source: 'sim-dis', time: '2026-10-29T11:00:00Z',
      silent: !!over.silent,
    },
    declared: over.noCm
      ? { record: null, band: null, tier: null, source: 'cm-service', time: null }
      : {
          record: { overall_status: 'CONFIG_STATUS_NOT_MISSION_CAPABLE', lifecycle: 'L',
                    baseline_id: 'BL-1', as_of: '2026-10-29T11:30:00Z',
                    manual_discrepancies: over.disc
                      ? [{ fault_code: 'FC-100', component: 'ENG-1', description: 'd', severity: 'MAJOR' }]
                      : [],
                    declaration: over.declaration ?? null },
          band: d, tier: 'edge-01', source: 'cm-service', time: '2026-10-29T11:30:00Z',
        },
    derived: over.noLogi
      ? { record: null, band: null, tier: null, source: 'fusion', time: null }
      : {
          record: { overall_severity: 'LOGISTICS_SEVERITY_OK', constraining_factors: [] },
          band: v, tier: 'edge-01', source: 'fusion', time: '2026-10-29T11:45:00Z',
        },
  },
});

const state = (id: string) => screen.getByTestId(id).getAttribute('data-state');

describe('SourcesPane', () => {
  afterEach(cleanup);

  it('agree: all three marks read agree', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready')} />);
    expect(state('mark-observed-declared')).toBe('agree');
    expect(state('mark-observed-derived')).toBe('agree');
    expect(state('mark-declared-derived')).toBe('agree');
  });

  it('1010-like: observed vs declared is marked and names both bands', () => {
    render(<SourcesPaneView data={body('ready', 'not-ready', 'ready', { disc: true })} />);
    expect(state('mark-observed-declared')).toBe('marked');
    expect(screen.getByTestId('mark-observed-declared').textContent).toContain('ready vs not-ready');
    expect(state('mark-observed-derived')).toBe('agree');
    expect(screen.getByTestId('discrepancies').textContent).toContain('FC-100');
    expect(screen.getByTestId('discrepancies').textContent).toContain('ENG-1');
  });

  it('silent: observed vs derived is marked and silent since is shown', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'limited', { silent: true })} />);
    expect(state('mark-observed-derived')).toBe('marked');
    expect(screen.getByTestId('silent').textContent).toContain('silent since');
  });

  it('missing rows: no-band', () => {
    render(<SourcesPaneView data={body('ready', null, null, { noCm: true, noLogi: true })} />);
    expect(state('mark-observed-declared')).toBe('no-band');
    expect(state('mark-observed-derived')).toBe('no-band');
    expect(state('mark-declared-derived')).toBe('no-band');
    expect(screen.getByTestId('col-declared').textContent).toContain('no record visible here');
  });

  it('columns are in order Observed, Declared, Derived', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready')} />);
    const ids = Array.from(document.querySelectorAll('[data-testid^="col-"]')).map(
      (e) => e.getAttribute('data-testid'));
    expect(ids).toEqual(['col-observed', 'col-declared', 'col-derived']);
  });

  it('no rollup: three bands, no combined wording, no reduction in source', () => {
    const { container } = render(
      <SourcesPaneView data={body('ready', 'not-ready', 'limited', { disc: true })} />);
    expect(container.querySelectorAll('[data-testid^="band-"]').length).toBe(3);
    const bad = /readiness|overall|rollup|summary|score/i;
    for (const el of Array.from(container.querySelectorAll('*'))) {
      if (el.closest('[data-testid^="col-"]')) continue;
      const own = Array.from(el.childNodes)
        .filter((n) => n.nodeType === 3).map((n) => n.textContent).join('');
      expect(own).not.toMatch(bad);
    }
    const forbidden = /\b(worst|rollup|readiness|overallBand|combinedBand)\b/;
    for (const f of ['../SourcesPane.tsx', '../../lib/sources.ts']) {
      const src = readFileSync(resolve(__dirname, f), 'utf-8');
      expect(src).not.toMatch(forbidden);
    }
  });

  it('declaration, full form: declared by is shown, no withheld row', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready', {
      declaration: { declared_by: 'op.atl', declared_at: '2026-10-29T10:00:00Z' } })} />);
    expect(screen.getByText('declared by')).toBeTruthy();
    expect(screen.getByText('op.atl')).toBeTruthy();
    expect(screen.queryByTestId('declaration-withheld')).toBeNull();
  });

  it('declaration, withheld form: one withheld row with the reference, no declared by', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready', {
      declaration: { withheld: true, reference: 'A1B2C3D4' } })} />);
    const row = screen.getByTestId('declaration-withheld');
    expect(row.textContent).toContain('declaration');
    expect(row.textContent).toContain('withheld from this account');
    expect(row.textContent).toContain('ref A1B2C3D4');
    expect(screen.queryByText('declared by')).toBeNull();
  });

  it('declaration, withheld form without a reference: no ref text', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready', {
      declaration: { withheld: true } })} />);
    expect(screen.getByTestId('declaration-withheld').textContent).not.toContain('ref ');
  });

  it('declaration, null: neither the withheld row nor declared by', () => {
    render(<SourcesPaneView data={body('ready', 'ready', 'ready', { declaration: null })} />);
    expect(screen.queryByTestId('declaration-withheld')).toBeNull();
    expect(screen.queryByText('declared by')).toBeNull();
  });
});
