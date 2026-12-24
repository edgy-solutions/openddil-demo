// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { mapRow as mapAssetElementTelemetry } from '../useAssetElementTelemetry';
import { mapCapabilityState } from '../useCapabilityState';
import { mapCmState } from '../useCmState';
import { mapEdgeBuffer } from '../useEdgeBuffer';
import { mapRow as mapElementLevel } from '../useElementLevel';
import { mapFleetAsset } from '../useFleetAssets';
import { mapLinkStatus } from '../useLinkStatus';
import { mapLogistics } from '../useLogisticsStatus';
import { mapRow as mapRegionFleetSummary } from '../useRegionFleetSummary';
import { mapRow as mapRegionTopFactors } from '../useRegionTopFactors';
import { mapRow as mapRegionWearTrends } from '../useRegionWearTrends';
import { mapEvent } from '../useTacticalEvents';
import { mapTelemetry } from '../useTelemetryLatest';
import { mapWindows } from '../useTelemetryWindows';

// A shape row may omit or null any column except the ones the server always
// fills. Each mapper must turn that into its documented defaults. For every
// mapper: one row holding only the key columns, one row with every other
// column the mapper reads set to null; both are compared whole.
function defaultsOf<R, O>(
  name: string,
  map: (row: R) => O,
  key: Partial<R>,
  columns: string[],
  expected: O,
  expectedForNulls: O = expected,
) {
  describe(`${name} over ShapeRow`, () => {
    it('defaults absent columns', () => {
      expect(map(key as R)).toEqual(expected);
    });
    it('defaults null columns', () => {
      const row = { ...key, ...Object.fromEntries(columns.map((c) => [c, null])) } as R;
      expect(map(row)).toEqual(expectedForNulls);
    });
  });
}

const operationalNulls = {
  power_state: null,
  functional_mode: null,
  health_state: null,
  actively_receiving: null,
  actively_transmitting: null,
};

defaultsOf(
  'mapAssetElementTelemetry',
  mapAssetElementTelemetry,
  { asset_id: 'a1', updated_at: 't' },
  ['platform_variant', 'profile_name', 'operational', 'observed_at', 'edge_id', 'region_id'],
  {
    asset_id: 'a1',
    platform_variant: '',
    profile_name: '',
    operational: {},
    observed_at: null,
    edge_id: '',
    region_id: '',
    updated_at: 't',
  },
);

defaultsOf(
  'mapCapabilityState',
  mapCapabilityState,
  { asset_id: 'a1', updated_at: 't' },
  ['capabilities', 'schema_version', 'mode', 'edge_id', 'region_id', 'observed_at'],
  {
    asset_id: 'a1',
    capabilities: [],
    schema_version: null,
    mode: null,
    edge_id: '',
    region_id: '',
    observed_at: null,
    updated_at: 't',
  },
);

defaultsOf(
  'mapCmState',
  mapCmState,
  { asset_id: 'a1' },
  [
    'baseline_id', 'lifecycle', 'overall_status', 'last_alerted_status', 'as_of',
    'last_observed_at', 'installed', 'mod_status', 'discrepancies', 'manual_discrepancies',
  ],
  {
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
  },
);

// No key column: an empty row is the "absent" case.
defaultsOf(
  'mapEdgeBuffer',
  mapEdgeBuffer,
  {},
  ['bridge_group_lag', 'hq_link_severed', 'probe_healthy', 'updated_at'],
  { bridge_group_lag: 0, hq_link_severed: false, probe_healthy: false, updated_at: null },
);

defaultsOf(
  'mapElementLevel',
  mapElementLevel,
  { element_path: 'p/q' },
  [
    'depth', 'health', 'health_band', 'temp_c', 'load_pct', 'tx_active', 'rx_active',
    'moved_by', 'subtree_changes_window',
  ],
  {
    element_path: 'p/q',
    depth: 0,
    health: null,
    health_band: null,
    temp_c: null,
    load_pct: null,
    tx_active: null,
    rx_active: null,
    moved_by: null,
    subtree_changes_window: 0,
  },
);

defaultsOf(
  'mapFleetAsset',
  mapFleetAsset,
  { asset_id: 'a1' },
  [
    'platform_variant', 'subsystem', 'callsign', 'force_id', 'last_sample_at', 'reporting_status',
    'reporting_status_at', 'schema_revision', 'edge_id', 'region_id', 'kinematics',
    'originator_nation', 'posture_status', 'posture_since', 'releasable_to', 'power_state',
    'functional_mode', 'health_state', 'actively_receiving', 'actively_transmitting',
  ],
  {
    asset_id: 'a1',
    platform_variant: null,
    subsystem: null,
    callsign: null,
    force_id: null,
    last_sample_at: null,
    reporting_status: null,
    reporting_status_at: null,
    schema_revision: 0,
    edge_id: null,
    region_id: null,
    position: null,
    originator_nation: null,
    posture_status: 'unspecified',
    posture_since: null,
    releasable_to: [],
    operational_state: operationalNulls,
  },
);

defaultsOf(
  'mapLinkStatus',
  mapLinkStatus,
  { id: 'edge-01' },
  ['link_state', 'traffic', 'declared_idle', 'heartbeat_age_s', 'last_heartbeat_at', 'bridge_lag', 'updated_at'],
  {
    id: 'edge-01',
    link_state: '',
    traffic: '',
    declared_idle: false,
    heartbeat_age_s: null,
    last_heartbeat_at: null,
    bridge_lag: 0,
    updated_at: null,
  },
);

defaultsOf(
  'mapLogistics',
  mapLogistics,
  { asset_id: 'a1' },
  [
    'edge_id', 'region_id', 'platform_variant', 'overall_severity', 'previous_severity',
    'constraining_factors', 'projected_mission_capable_remaining_seconds',
    'projected_time_to_next_constraint_seconds', 'cm_baseline_id', 'status_revision',
    'computed_at', 'latest_telemetry_sample_time', 'is_transition', 'is_initial',
  ],
  {
    asset_id: 'a1',
    edge_id: null,
    region_id: null,
    platform_variant: null,
    overall_severity: 'LOGISTICS_SEVERITY_UNSPECIFIED',
    previous_severity: null,
    constraining_factors: [],
    projected_mission_capable_remaining_seconds: null,
    projected_time_to_next_constraint_seconds: null,
    cm_baseline_id: null,
    status_revision: 0,
    computed_at: null,
    latest_telemetry_sample_time: null,
    is_transition: false,
    is_initial: false,
  },
);

defaultsOf(
  'mapRegionFleetSummary',
  mapRegionFleetSummary,
  { region_id: 'r1' },
  [
    'releasability_class', 'nominal', 'degraded', 'critical', 'non_operational', 'destroyed',
    'deactivated', 'removed', 'asset_count', 'observed_at',
  ],
  {
    region_id: 'r1',
    releasability_class: '',
    nominal: 0,
    degraded: 0,
    critical: 0,
    non_operational: 0,
    destroyed: 0,
    deactivated: 0,
    removed: 0,
    asset_count: 0,
    observed_at: null,
  },
);

defaultsOf(
  'mapRegionTopFactors',
  mapRegionTopFactors,
  { region_id: 'r1' },
  ['factors', 'observed_at'],
  { region_id: 'r1', factors: [], observed_at: null, merged_lossy: false, partial_count: 1 },
);

defaultsOf(
  'mapRegionWearTrends',
  mapRegionWearTrends,
  { region_id: 'r1' },
  ['components', 'observed_at'],
  { region_id: 'r1', components: [], observed_at: null, merged_lossy: false, partial_count: 1 },
);

defaultsOf(
  'mapEvent',
  mapEvent,
  { id: 'e1' },
  ['source', 'type', 'subject', 'severity', 'time', 'data'],
  {
    id: 'e1',
    source: '',
    type: '',
    subject: '',
    severity: null,
    severityAxis: 'unknown',
    severityBand: 'not_reported',
    time: '',
    data: {},
  },
);

defaultsOf(
  'mapTelemetry',
  mapTelemetry,
  { asset_id: 'a1' },
  [
    'platform_variant', 'subsystem', 'callsign', 'force_id', 'kinematics', 'sustainment',
    'provenance', 'last_sample_at', 'schema_revision', 'posture_status', 'posture_since',
    'power_state', 'functional_mode', 'health_state', 'actively_receiving', 'actively_transmitting',
  ],
  {
    asset_id: 'a1',
    platform_variant: null,
    subsystem: null,
    callsign: null,
    force_id: null,
    kinematics: null,
    sustainment: null,
    provenance: {},
    last_sample_at: null,
    schema_revision: 0,
    posture_status: 'unspecified',
    posture_since: null,
    operational_state: operationalNulls,
  },
);

defaultsOf(
  'mapWindows',
  mapWindows,
  { asset_id: 'a1' },
  [
    'edge_id', 'region_id', 'platform_variant', 'fluid_trends', 'consumable_trends',
    'component_wear_trends', 'window_duration_seconds', 'sample_count', 'computed_at', 'element_rollup',
  ],
  {
    asset_id: 'a1',
    edge_id: null,
    region_id: null,
    platform_variant: null,
    fluid_trends: {},
    consumable_trends: [],
    component_wear_trends: [],
    window_duration_seconds: null,
    sample_count: null,
    computed_at: null,
    element_rollup: null,
  },
);

describe('Electric boolean encoding', () => {
  it('reads the literal "t" as true', () => {
    expect(mapEdgeBuffer({ hq_link_severed: 't', probe_healthy: 't' })).toMatchObject({
      hq_link_severed: true,
      probe_healthy: true,
    });
  });
});

// The two mappers that read a list also default each field of a list item.
// An item with every field absent, and one with every field null, are
// compared whole, so removing any item default fails.
describe('list item defaults', () => {
  it('mapRegionTopFactors defaults every field of a factor', () => {
    const empty = { factor_id: '', count: 0, severity_breakdown: {} };
    for (const item of [{}, { factor_id: null, factorId: null, count: null, severity_breakdown: null, severityBreakdown: null }]) {
      expect(mapRegionTopFactors({ region_id: 'r1', factors: [item] } as Parameters<typeof mapRegionTopFactors>[0])).toEqual({
        region_id: 'r1',
        factors: [empty],
        observed_at: null,
        merged_lossy: false,
        partial_count: 1,
      });
    }
  });
  it('mapRegionWearTrends defaults every field of a component', () => {
    const empty = { component_id: '', unit: '', mean_rul_remaining: 0, asset_count: 0 };
    for (const item of [
      {},
      { component_id: null, componentId: null, unit: null, mean_rul_remaining: null, meanRulRemaining: null, asset_count: null, assetCount: null },
    ]) {
      expect(mapRegionWearTrends({ region_id: 'r1', components: [item] } as Parameters<typeof mapRegionWearTrends>[0])).toEqual({
        region_id: 'r1',
        components: [empty],
        observed_at: null,
        merged_lossy: false,
        partial_count: 1,
      });
    }
  });
});
