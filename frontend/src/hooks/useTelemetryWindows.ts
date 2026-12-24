// useTelemetryWindows — rolling-window aggregations for one asset.
// Source: asset_telemetry_windows, filtered by asset_id.
//
// fluid_trends / consumable_trends / component_wear_trends are jsonb blobs
// mirroring the WindowedTelemetry proto (slope + latest + r_squared per
// signal). Used by per-asset trend charts.
import { num, useTableShape, sqlLiteral, type ShapeResult, type ShapeRow } from './electric';
import type { Condition } from '../lib/condition';

/** Asset-level rollup of the per-element snapshot, derived at the owning
 *  edge (proto JSON, snake_case). Absent numeric keys are proto3 zero
 *  defaults; consumers read them as 0. */
export interface ElementRollup {
  profile_name?: string;
  element_count?: number;
  critical_count?: number;
  degraded_count?: number;
  avg_temp_c?: number;
  avg_load_pct?: number;
  /** RFC3339 timestamp of the snapshot the edge rolled up. */
  observed_at?: string;
  core_temp_c?: number;
  uptime_hours?: number;
  /** Resolved DIS-state condition; absent when no source claims. */
  condition?: Condition;
}

export interface TelemetryWindows {
  asset_id: string;
  /** Owning edge stamped by the projector; null when unstamped. */
  edge_id: string | null;
  /** Owning region stamped by the projector; null when unstamped. */
  region_id: string | null;
  platform_variant: string | null;
  /** map<string, ScalarTrend> — keyed by fluid name (e.g. fuel_remaining). */
  fluid_trends: Record<string, unknown>;
  consumable_trends: unknown[];
  component_wear_trends: unknown[];
  window_duration_seconds: number | null;
  sample_count: number | null;
  computed_at: string | null;
  /** Edge-derived element rollup; null when the asset has no element profile. */
  element_rollup: ElementRollup | null;
}

function nullableNum(v: unknown): number | null {
  return v === null || v === undefined || v === '' ? null : num(v);
}

export function mapWindows(row: ShapeRow<TelemetryWindows, 'asset_id'>): TelemetryWindows {
  return {
    asset_id: row.asset_id,
    edge_id: row.edge_id ?? null,
    region_id: row.region_id ?? null,
    platform_variant: row.platform_variant ?? null,
    fluid_trends: row.fluid_trends ?? {},
    consumable_trends: row.consumable_trends ?? [],
    component_wear_trends: row.component_wear_trends ?? [],
    window_duration_seconds: nullableNum(row.window_duration_seconds),
    sample_count: nullableNum(row.sample_count),
    computed_at: row.computed_at ?? null,
    element_rollup: row.element_rollup ?? null,
  };
}

/** Windowed telemetry for one asset. Returns at most one row in `data`. */
export function useTelemetryWindows(assetId: string): ShapeResult<TelemetryWindows> {
  return useTableShape('asset_telemetry_windows', mapWindows, {
    where: `asset_id = ${sqlLiteral(assetId)}`,
  });
}

/** Windowed telemetry for the whole fleet — for HQ wear-trend rollups. */
export function useAllTelemetryWindows(): ShapeResult<TelemetryWindows> {
  return useTableShape('asset_telemetry_windows', mapWindows);
}

export interface RegionElementCounts {
  critical: number;
  degraded: number;
  elements: number;
  rollups: number;
}

/** Sum the element-band counts of each row's rollup per region. Rows with
 *  no region land under "" (shown, never dropped); rows with no rollup
 *  contribute nothing. Absent numeric keys count as 0. */
export function elementCountsByRegion(
  rows: TelemetryWindows[],
): Map<string, RegionElementCounts> {
  const out = new Map<string, RegionElementCounts>();
  for (const row of rows) {
    const r = row.element_rollup;
    if (!r) continue;
    const key = row.region_id ?? '';
    let e = out.get(key);
    if (!e) {
      e = { critical: 0, degraded: 0, elements: 0, rollups: 0 };
      out.set(key, e);
    }
    e.critical += num(r.critical_count);
    e.degraded += num(r.degraded_count);
    e.elements += num(r.element_count);
    e.rollups += 1;
  }
  return out;
}
