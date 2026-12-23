// regionReads -- the three combined region reads: answer kinds, strict
// validation, nulls kept as nulls, and messages that hold no answer value.
import { describe, expect, it, vi } from 'vitest';
import {
  loadRegionFleetSummary,
  loadRegionTopFactors,
  loadRegionWearTrends,
} from '../regionReads';

const MARKS = { observed_at: '2030-01-01T00:00:00Z', merged_lossy: false, partial_count: 1, rows_left_out: 0 };
const FLEET = {
  region_id: 'region-a', nominal: 3, degraded: 2, critical: 1, non_operational: 0,
  destroyed: 0, deactivated: 0, removed: 0, asset_count: 6, ...MARKS,
};
const FACTORS = {
  region_id: 'region-a', ...MARKS,
  factors: [{ factor_id: 'f-1', count: 4, severity_breakdown: { OK: 3, DEGRADED: 1 } }],
};
const WEAR = {
  region_id: 'region-a', ...MARKS,
  components: [{ component_id: 'c-1', unit: 'hours', mean_rul_remaining: 12.5, asset_count: 2 }],
};

const json = (body: unknown, status = 200) => async () =>
  new Response(JSON.stringify(body), { status });
const status = (code: number) => async () => new Response('', { status: code });
const asFetch = (f: unknown) => f as typeof fetch;

describe('loaders: ok', () => {
  it('reads the fleet route and asks with same-origin credentials', async () => {
    const f = vi.fn(json({ regions: [FLEET], rows_left_out: 2 }));
    const r = await loadRegionFleetSummary(asFetch(f));
    expect(f).toHaveBeenCalledWith('/region/fleet-summary', { credentials: 'same-origin' });
    expect(r).toEqual({ kind: 'ok', regions: [FLEET], rowsLeftOut: 2 });
  });

  it('reads the top-factors route with factorsMayBeCut', async () => {
    const f = vi.fn(json({ regions: [FACTORS], rows_left_out: 0, factors_may_be_cut: true }));
    const r = await loadRegionTopFactors(asFetch(f));
    expect(f).toHaveBeenCalledWith('/region/top-factors', { credentials: 'same-origin' });
    expect(r).toEqual({ kind: 'ok', regions: [FACTORS], rowsLeftOut: 0, factorsMayBeCut: true });
  });

  it('reads the wear-trends route', async () => {
    const f = vi.fn(json({ regions: [WEAR], rows_left_out: 1 }));
    const r = await loadRegionWearTrends(asFetch(f));
    expect(f).toHaveBeenCalledWith('/region/wear-trends', { credentials: 'same-origin' });
    expect(r).toEqual({ kind: 'ok', regions: [WEAR], rowsLeftOut: 1 });
  });

  it('accepts an empty region list', async () => {
    const r = await loadRegionFleetSummary(asFetch(json({ regions: [], rows_left_out: 0 })));
    expect(r).toEqual({ kind: 'ok', regions: [], rowsLeftOut: 0 });
  });
});

describe('loaders: nulls come through as nulls', () => {
  it('a region with partial_count 0 and null counts', async () => {
    const empty = {
      ...FLEET, nominal: null, degraded: null, critical: null, non_operational: null,
      destroyed: null, deactivated: null, removed: null, asset_count: null,
      partial_count: 0, rows_left_out: 2, observed_at: null,
    };
    const r = await loadRegionFleetSummary(asFetch(json({ regions: [empty], rows_left_out: 2 })));
    expect(r).toEqual({ kind: 'ok', regions: [empty], rowsLeftOut: 2 });
  });

  it('null factors, and a null severity breakdown', async () => {
    const none = { ...FACTORS, factors: null, partial_count: 0 };
    const nb = { ...FACTORS, factors: [{ factor_id: 'f', count: 1, severity_breakdown: null }] };
    const r = await loadRegionTopFactors(asFetch(json(
      { regions: [none, nb], rows_left_out: 0, factors_may_be_cut: true })));
    expect(r.kind === 'ok' && r.regions[0].factors).toBeNull();
    expect(r.kind === 'ok' && r.regions[1].factors?.[0].severity_breakdown).toBeNull();
  });

  it('null components, a null mean and a null unit', async () => {
    const none = { ...WEAR, components: null, partial_count: 0 };
    const nm = { ...WEAR, components: [{ component_id: 'c', unit: null, mean_rul_remaining: null, asset_count: 0 }] };
    const r = await loadRegionWearTrends(asFetch(json({ regions: [none, nm], rows_left_out: 0 })));
    expect(r.kind === 'ok' && r.regions[0].components).toBeNull();
    expect(r.kind === 'ok' && r.regions[1].components?.[0]).toEqual(
      { component_id: 'c', unit: null, mean_rul_remaining: null, asset_count: 0 });
  });
});

describe('loaders: absent and error', () => {
  it.each([401, 403, 404])('%i is absent, with its status', async (code) => {
    expect(await loadRegionFleetSummary(asFetch(status(code)))).toEqual({ kind: 'absent', status: code });
    expect(await loadRegionTopFactors(asFetch(status(code)))).toEqual({ kind: 'absent', status: code });
    expect(await loadRegionWearTrends(asFetch(status(code)))).toEqual({ kind: 'absent', status: code });
  });

  it('500 is an error', async () => {
    const r = await loadRegionFleetSummary(asFetch(status(500)));
    expect(r.kind).toBe('error');
  });

  it('a failed request is an error', async () => {
    const f = async () => { throw new Error('network down'); };
    expect((await loadRegionWearTrends(asFetch(f))).kind).toBe('error');
  });

  it('an HTML body (the app shell) is an error', async () => {
    const f = async () => new Response('<!doctype html><html></html>', { status: 200 });
    for (const load of [loadRegionFleetSummary, loadRegionTopFactors, loadRegionWearTrends]) {
      expect((await load(asFetch(f))).kind).toBe('error');
    }
  });

  it.each([
    ['not an object', []],
    ['regions not a list', { regions: {}, rows_left_out: 0 }],
    ['rows_left_out missing', { regions: [] }],
    ['rows_left_out negative', { regions: [], rows_left_out: -1 }],
    ['rows_left_out fractional', { regions: [], rows_left_out: 1.5 }],
  ])('a body that is %s is an error', async (_n, body) => {
    expect((await loadRegionFleetSummary(asFetch(json(body)))).kind).toBe('error');
  });

  it('top factors without factors_may_be_cut is an error', async () => {
    const r = await loadRegionTopFactors(asFetch(json({ regions: [FACTORS], rows_left_out: 0 })));
    expect(r.kind).toBe('error');
  });
});

describe('loaders: strict validation refuses the whole answer', () => {
  const fleetWith = (patch: Record<string, unknown>) => ({ ...FLEET, ...patch });
  const refused = async (load: (f: typeof fetch) => Promise<{ kind: string }>, body: unknown) =>
    (await load(asFetch(json(body)))).kind === 'error';
  const fleetBody = (...regions: unknown[]) => ({ regions, rows_left_out: 0 });

  it.each([
    ['a fractional count', { nominal: 1.5 }],
    ['a negative count', { degraded: -1 }],
    ['a count as text', { critical: '3' }],
    ['a missing count', { removed: undefined }],
    ['a missing region_id', { region_id: undefined }],
    ['observed_at not text', { observed_at: 5 }],
    ['merged_lossy not a boolean', { merged_lossy: 'no' }],
    ['partial_count null', { partial_count: null }],
    ['rows_left_out missing', { rows_left_out: undefined }],
  ])('fleet: %s', async (_n, patch) => {
    expect(await refused(loadRegionFleetSummary, fleetBody(FLEET, fleetWith(patch)))).toBe(true);
  });

  it('does not drop the one bad entry and keep the rest', async () => {
    const r = await loadRegionFleetSummary(asFetch(json(fleetBody(FLEET, fleetWith({ nominal: -3 })))));
    expect(r.kind).toBe('error');
  });

  it.each([
    ['a mean as text', { mean_rul_remaining: '1' }],
    ['a unit that is a number', { unit: 3 }],
    ['an asset_count that is null', { asset_count: null }],
    ['a component without an id', { component_id: undefined }],
  ])('wear: %s', async (_n, patch) => {
    const comp = { ...WEAR.components[0], ...patch };
    const body = { regions: [{ ...WEAR, components: [comp] }], rows_left_out: 0 };
    expect(await refused(loadRegionWearTrends, body)).toBe(true);
  });

  it('wear: components not a list', async () => {
    expect(await refused(loadRegionWearTrends,
      { regions: [{ ...WEAR, components: 'x' }], rows_left_out: 0 })).toBe(true);
  });

  it.each([
    ['a breakdown that is a list', []],
    ['a breakdown holding text', { OK: 'many' }],
    ['a breakdown holding null', { OK: null }],
  ])('top factors: %s', async (_n, sb) => {
    const fac = { factor_id: 'f', count: 1, severity_breakdown: sb };
    const body = { regions: [{ ...FACTORS, factors: [fac] }], rows_left_out: 0, factors_may_be_cut: true };
    expect(await refused(loadRegionTopFactors, body)).toBe(true);
  });

  it('top factors: a factor count that is null', async () => {
    const fac = { factor_id: 'f', count: null, severity_breakdown: null };
    const body = { regions: [{ ...FACTORS, factors: [fac] }], rows_left_out: 0, factors_may_be_cut: true };
    expect(await refused(loadRegionTopFactors, body)).toBe(true);
  });

  it('a refusal message names the shape and holds no value from the answer', async () => {
    const secretId = 'region-SECRET-ID';
    const secretUnit = 'unit-SECRET';
    const bad = {
      region_id: secretId, ...MARKS,
      components: [{ component_id: 'comp-SECRET', unit: secretUnit, mean_rul_remaining: 'SECRET-MEAN', asset_count: 7 }],
    };
    const r = await loadRegionWearTrends(asFetch(json({ regions: [bad], rows_left_out: 0 })));
    expect(r.kind).toBe('error');
    const message = r.kind === 'error' ? r.message : '';
    expect(message).toMatch(/mean_rul_remaining/);
    for (const v of [secretId, secretUnit, 'comp-SECRET', 'SECRET', '7']) expect(message).not.toContain(v);

    const badCount = await loadRegionFleetSummary(asFetch(json(fleetBody(fleetWith({ region_id: 'region-SECRET', nominal: 987654.5 })))));
    const m2 = badCount.kind === 'error' ? badCount.message : '';
    expect(m2).toMatch(/nominal/);
    expect(m2).not.toContain('987654');
    expect(m2).not.toContain('SECRET');
  });
});

describe('loaders: the reason of an error', () => {
  const reasonOf = (r: { kind: string }) => (r as { reason?: string }).reason;

  it('a request that threw is "network", and the thrown text is in no reason', async () => {
    const marker = 'MARKER-thrown-text';
    const f = async () => { throw new Error(marker); };
    for (const load of [loadRegionFleetSummary, loadRegionTopFactors, loadRegionWearTrends]) {
      const r = await load(asFetch(f));
      expect(r.kind).toBe('error');
      expect(reasonOf(r)).toBe('network');
      expect(reasonOf(r)).not.toContain(marker);
    }
  });

  it('a non-ok status other than 401, 403, 404 is "status <n>"', async () => {
    expect(reasonOf(await loadRegionFleetSummary(asFetch(status(502))))).toBe('status 502');
    expect(reasonOf(await loadRegionTopFactors(asFetch(status(500))))).toBe('status 500');
    expect(reasonOf(await loadRegionWearTrends(asFetch(status(429))))).toBe('status 429');
  });

  it('an answer that is not JSON is "not JSON"', async () => {
    const f = async () => new Response('<!doctype html>', { status: 200 });
    expect(reasonOf(await loadRegionFleetSummary(asFetch(f)))).toBe('not JSON');
    expect(reasonOf(await loadRegionTopFactors(asFetch(f)))).toBe('not JSON');
  });

  it('an answer without {regions, rows_left_out} is "shape"', async () => {
    expect(reasonOf(await loadRegionFleetSummary(asFetch(json({ regions: [] }))))).toBe('shape');
    expect(reasonOf(await loadRegionWearTrends(asFetch(json([]))))).toBe('shape');
  });

  it('a refused entry is "refused: <message>", with no value from the answer', async () => {
    const bad = { ...FLEET, asset_count: 987654.5, region_id: 'region-SECRET' };
    const r = await loadRegionFleetSummary(asFetch(json({ regions: [bad], rows_left_out: 0 })));
    expect(reasonOf(r)).toBe('refused: fleet region.asset_count is not a count or null');
    expect(reasonOf(r)).not.toContain('SECRET');
    expect(reasonOf(r)).not.toContain('987654');
  });

  it('a refused factors_may_be_cut is "refused: ..."', async () => {
    const r = await loadRegionTopFactors(asFetch(json({ regions: [FACTORS], rows_left_out: 0 })));
    expect(reasonOf(r)).toBe('refused: factors_may_be_cut is not a boolean');
  });
});
