import '../../index.css';
import { afterEach, describe, expect, it } from 'vitest';
import { page } from '@vitest/browser/context';
import { cleanup, render } from '@testing-library/react';
import { SourcesPaneView } from '../SourcesPane';
import type { SourcesBody } from '../../lib/sources';

const WORDS = 'not mission capable pending parts review';

const fixture = (): SourcesBody => ({
  asset_id: 'dis:1:1:1010',
  platform_variant: 'MRAD_Sensor',
  served_at: '2026-10-29T12:00:00Z',
  sources: {
    observed: {
      record: { operational_status: 'operational', health_state: 'HEALTHY',
                reporting_status: 'reporting', last_sample_at: '2026-10-29T11:00:00Z' },
      band: 'ready', tier: 'edge-01', source: 'sim-dis', time: '2026-10-29T11:00:00Z', silent: false,
    },
    declared: {
      record: {
        overall_status: 'CONFIG_STATUS_NOT_MISSION_CAPABLE', lifecycle: 'L', baseline_id: 'BL-1',
        as_of: '2026-10-29T11:30:00Z', manual_discrepancies: [], declaration: null,
        maintenance_constraint_reason_code: 'CONFIG_STATUS_NOT_MISSION_CAPABLE_PENDING_PARTS',
        maintenance_note: WORDS,
      },
      band: 'not-ready', tier: 'edge-01', source: 'cm-service', time: '2026-10-29T11:30:00Z',
    },
    derived: {
      record: { overall_severity: 'LOGISTICS_SEVERITY_OK', constraining_factors: [] },
      band: 'ready', tier: 'edge-01', source: 'fusion', time: '2026-10-29T11:45:00Z',
    },
  },
} as unknown as SourcesBody);

// Ancestor chain copied from MaintainerApp.tsx (pinned by maintainerLayoutPin.test.ts).
function Harness() {
  return (
    <div className="font-mono h-full flex flex-col overflow-hidden bg-slate-950 text-slate-200"
         style={{ width: '100vw', height: '100vh' }}>
      <main className="flex-1 grid grid-cols-3 grid-rows-[minmax(0,1fr)] gap-4 p-4 overflow-hidden min-h-0">
        <div className="col-span-2 flex flex-col gap-4 overflow-hidden" />
        <div className="col-span-1 flex flex-col gap-4 overflow-y-auto pr-2 pb-4 min-h-0 max-h-[calc(100vh-140px)]">
          <SourcesPaneView data={fixture()} />
        </div>
      </main>
    </div>
  );
}

describe('SourcesPane real layout', () => {
  afterEach(cleanup);

  for (const w of [1366, 1600, 1920, 2560]) {
    it(`width ${w}`, async () => {
      await page.viewport(w, 900);
      const { container } = render(<Harness />);
      const pane = container.querySelector('[data-testid="sources-pane"]') as HTMLElement;
      // Guard: Tailwind must be applied, or every assertion below passes vacuously.
      expect(getComputedStyle(container.querySelector('main')!).display).toBe('grid');

      const probe = document.createElement('span');
      probe.textContent = '0000000000';
      probe.style.visibility = 'hidden';
      probe.style.position = 'absolute';
      probe.className = 'text-xs';
      pane.appendChild(probe);
      const ch = probe.getBoundingClientRect().width / 10;
      probe.remove();

      const values = Array.from(container.querySelectorAll<HTMLElement>('[data-testid="row-value"]'));
      expect(values.length).toBeGreaterThan(0);
      const minCh = Math.min(...values.map((v) => v.getBoundingClientRect().width)) / ch;
      for (const v of values) {
        expect(v.getBoundingClientRect().width / ch).toBeGreaterThanOrEqual(8);
      }

      for (const el of Array.from(container.querySelectorAll<HTMLElement>('*'))) {
        expect(getComputedStyle(el).wordBreak).not.toBe('break-all');
      }

      const cards = ['observed', 'declared', 'derived'].map(
        (n) => container.querySelector(`[data-testid="col-${n}"]`) as HTMLElement);
      const tops = cards.map((c) => Math.round(c.getBoundingClientRect().top));
      const perRow = new Set(tops).size === 1 ? 3 : (new Set(tops).size === 3 ? 1 : 2);
      expect(perRow).toBe(w >= 2560 ? 3 : 1);
      if (w <= 1600) {
        for (let i = 1; i < cards.length; i++) {
          expect(cards[i].getBoundingClientRect().top)
            .toBeGreaterThanOrEqual(cards[i - 1].getBoundingClientRect().bottom);
        }
      }

      // No word of the ordinary-words value is split across lines.
      const target = values.find((v) => v.textContent === WORDS)!;
      expect(target).toBeTruthy();
      const node = target.firstChild as Text;
      let pos = 0;
      for (const word of WORDS.split(' ')) {
        const r = document.createRange();
        r.setStart(node, pos);
        r.setEnd(node, pos + word.length);
        expect(r.getClientRects().length, `word "${word}" at ${w}`).toBe(1);
        pos += word.length + 1;
      }

      console.log(`[layout] width=${w} cards_per_row=${perRow} min_value_width_ch=${minCh.toFixed(1)}`);
    });
  }
});
