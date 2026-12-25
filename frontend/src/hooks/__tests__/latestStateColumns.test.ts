// @vitest-environment jsdom
// The shape of telemetry_latest_state names the columns the browser reads,
// and no others, so a column added to the table does not reach the browser.
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

let captured: Array<{ params: Record<string, string> }> = [];
let rows: Record<string, unknown>[] = [];
vi.mock('@electric-sql/react', () => ({
  useShape: (opts: unknown) => {
    captured.push(opts as (typeof captured)[number]);
    return { data: rows, isLoading: false, isError: false, lastSyncedAt: 1, error: undefined };
  },
}));

import { LATEST_STATE_COLUMNS } from '../latestStateColumns';
import { useFleetAssets, useFleetAssetsForTier } from '../useFleetAssets';
import { useTelemetryLatest } from '../useTelemetryLatest';

// Columns of the table that no screen reads. Each is in the table today;
// none may be asked for.
const NOT_READ = [
  'updated_at', 'operational_status', 'operational_status_at', 'label_key', 'label',
  'emitting', 'emitting_at', 'launcher_raised', 'launcher_raised_at',
];

const HOOKS: Array<[string, () => unknown]> = [
  ['useFleetAssets', () => useFleetAssets()],
  ['useFleetAssetsForTier', () => useFleetAssetsForTier({ column: 'edge_id', value: 'edge-01' } as never)],
  ['useTelemetryLatest', () => useTelemetryLatest('dis:9:9:9001')],
];

/** The column names one hook's mapper reads from a row. */
function columnsRead(hook: () => unknown): Set<string> {
  const read = new Set<string>();
  rows = [new Proxy({}, {
    get(_t, key) {
      if (typeof key === 'string') read.add(key);
      return undefined;
    },
  })];
  renderHook(hook);
  rows = [];
  return read;
}

beforeEach(() => {
  captured = [];
  rows = [];
});

describe('telemetry_latest_state shape columns', () => {
  it.each(HOOKS)('%s asks for the named columns, and only those', (_name, hook) => {
    renderHook(hook);
    expect(captured.length).toBeGreaterThan(0);
    for (const c of captured) {
      expect(c.params.table).toBe('telemetry_latest_state');
      expect(c.params.columns).toBe(LATEST_STATE_COLUMNS.join(','));
    }
  });

  it.each(HOOKS)('%s does not ask for a column no screen reads', (_name, hook) => {
    renderHook(hook);
    const asked = captured[0].params.columns.split(',');
    for (const c of NOT_READ) expect(asked).not.toContain(c);
  });

  it('the two mappers together read exactly the named columns', () => {
    const read = new Set<string>();
    for (const [, hook] of HOOKS) for (const k of columnsRead(hook)) read.add(k);
    expect([...read].sort()).toEqual([...LATEST_STATE_COLUMNS].sort());
  });

  it.each(HOOKS)('%s reads no column outside the list', (_name, hook) => {
    const outside = [...columnsRead(hook)].filter(
      (k) => !(LATEST_STATE_COLUMNS as readonly string[]).includes(k));
    expect(outside).toEqual([]);
  });

  it('the list keeps the primary key and repeats no column', () => {
    expect(LATEST_STATE_COLUMNS).toContain('asset_id');
    expect(new Set(LATEST_STATE_COLUMNS).size).toBe(LATEST_STATE_COLUMNS.length);
  });
});
