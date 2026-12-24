/**
 * The columns of `telemetry_latest_state` the browser reads, and no others.
 *
 * Both hooks that subscribe to the table ask the gateway's shape for these
 * columns only, so a column added to the table later does not reach the
 * browser until it is named here. Each one is read by `mapFleetAsset`
 * (useFleetAssets.ts) or `mapTelemetry` (useTelemetryLatest.ts), and a test
 * holds that the two mappers read exactly this list.
 *
 * `asset_id` is the table's primary key, which Electric requires in every
 * column list. `edge_id` and `region_id` are also the columns a tier's
 * `where` names; `originator_nation` and `releasable_to` are the columns of
 * the gateway's nation predicate.
 */
export const LATEST_STATE_COLUMNS = [
  'asset_id',
  'platform_variant',
  'subsystem',
  'callsign',
  'force_id',
  'kinematics',
  'sustainment',
  'provenance',
  'last_sample_at',
  'schema_revision',
  'edge_id',
  'region_id',
  'originator_nation',
  'releasable_to',
  'reporting_status',
  'reporting_status_at',
  'posture_status',
  'posture_since',
  'power_state',
  'functional_mode',
  'health_state',
  'actively_receiving',
  'actively_transmitting',
] as const;
