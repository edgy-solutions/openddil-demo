// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { mapCmState } from '../useCmState';
import { mapEvent } from '../useTacticalEvents';
import { mapWindows } from '../useTelemetryWindows';
import { mapCapabilityState } from '../useCapabilityState';

// A shape row may omit or null any column except the ones the server always
// fills. Each mapper must turn that into its documented defaults.
describe('mappers over ShapeRow', () => {
  it('mapCmState defaults absent columns', () => {
    expect(mapCmState({ asset_id: 'a1' })).toEqual({
      asset_id: 'a1',
      baseline_id: null,
      lifecycle: 'LIFECYCLE_UNSPECIFIED',
      overall_status: 'CONFIG_STATUS_UNSPECIFIED',
      last_alerted_status: null,
      as_of: null,
      last_observed_at: null,
      installed: [],
      mod_status: [],
      discrepancies: [],
      manual_discrepancies: [],
    });
  });

  it('mapCmState defaults null columns', () => {
    const out = mapCmState({
      asset_id: 'a1',
      lifecycle: null,
      overall_status: null,
      installed: null,
      mod_status: null,
      discrepancies: null,
      manual_discrepancies: null,
    });
    expect(out.lifecycle).toBe('LIFECYCLE_UNSPECIFIED');
    expect(out.overall_status).toBe('CONFIG_STATUS_UNSPECIFIED');
    expect(out.installed).toEqual([]);
    expect(out.manual_discrepancies).toEqual([]);
  });

  it('mapEvent defaults absent columns', () => {
    const out = mapEvent({ id: 'e1' });
    expect(out).toMatchObject({
      id: 'e1',
      source: '',
      type: '',
      subject: '',
      severity: null,
      time: '',
      data: {},
    });
  });

  it('mapEvent defaults null columns', () => {
    const out = mapEvent({ id: 'e1', source: null, type: null, subject: null, severity: null, time: null, data: null });
    expect(out).toMatchObject({ source: '', type: '', subject: '', severity: null, time: '', data: {} });
  });

  it('mapWindows defaults absent and null columns', () => {
    for (const row of [{ asset_id: 'a1' }, { asset_id: 'a1', fluid_trends: null, sample_count: null, element_rollup: null }]) {
      expect(mapWindows(row)).toMatchObject({
        asset_id: 'a1',
        edge_id: null,
        fluid_trends: {},
        consumable_trends: [],
        component_wear_trends: [],
        window_duration_seconds: null,
        sample_count: null,
        element_rollup: null,
      });
    }
  });

  it('mapCapabilityState defaults absent and null columns', () => {
    for (const extra of [{}, { capabilities: null, edge_id: null, region_id: null, mode: null }]) {
      expect(mapCapabilityState({ asset_id: 'a1', updated_at: 't', ...extra })).toMatchObject({
        asset_id: 'a1',
        capabilities: [],
        mode: null,
        edge_id: '',
        region_id: '',
        updated_at: 't',
      });
    }
  });
});
