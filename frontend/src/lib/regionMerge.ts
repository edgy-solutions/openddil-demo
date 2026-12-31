// regionMerge -- theater-level views over the per-region combined entries.
// Pure functions. Unknown is never a number: a region with no readable rows
// is left out and counted, a null stays null, and nothing is turned into 0.
import type {
  RegionFactorEntry,
  RegionFleetEntry,
  RegionTopFactorsEntry,
  RegionWearComponentEntry,
  RegionWearTrendsEntry,
} from './regionReads';

export interface FleetTotals {
  nominal: number;
  degraded: number;
  critical: number;
  non_operational: number;
  asset_count: number;
}

export interface FleetBucketSum {
  /** Null when no region has counts. */
  totals: FleetTotals | null;
  /** Regions left out of the totals because they have no counts. */
  regionsWithoutCounts: number;
}

/** A region has counts when every count the totals use is known. */
function fleetCounts(r: RegionFleetEntry): FleetTotals | null {
  const { nominal, degraded, critical, non_operational, asset_count } = r;
  if (nominal === null || degraded === null || critical === null
    || non_operational === null || asset_count === null) return null;
  return { nominal, degraded, critical, non_operational, asset_count };
}

export function sumFleetBuckets(rows: RegionFleetEntry[]): FleetBucketSum {
  let totals: FleetTotals | null = null;
  let regionsWithoutCounts = 0;
  for (const r of rows) {
    const c = fleetCounts(r);
    if (!c) {
      regionsWithoutCounts += 1;
      continue;
    }
    totals = totals
      ? {
        nominal: totals.nominal + c.nominal,
        degraded: totals.degraded + c.degraded,
        critical: totals.critical + c.critical,
        non_operational: totals.non_operational + c.non_operational,
        asset_count: totals.asset_count + c.asset_count,
      }
      : c;
  }
  return { totals, regionsWithoutCounts };
}

export interface MergedTopFactors {
  factors: RegionFactorEntry[];
  /** Regions left out because their factor list is null. */
  regionsWithoutFactors: number;
}

export function mergeTopFactors(rows: RegionTopFactorsEntry[], n: number): MergedTopFactors {
  const merged = new Map<string, RegionFactorEntry>();
  let regionsWithoutFactors = 0;
  for (const row of rows) {
    if (row.factors === null) {
      regionsWithoutFactors += 1;
      continue;
    }
    for (const f of row.factors) {
      const existing = merged.get(f.factor_id);
      if (!existing) {
        merged.set(f.factor_id, {
          factor_id: f.factor_id,
          count: f.count,
          // A first contribution that adds nothing has nothing to break down.
          severity_breakdown: f.severity_breakdown === null
            ? (f.count > 0 ? null : {})
            : { ...f.severity_breakdown },
        });
        continue;
      }
      // A contribution that adds nothing cannot make the breakdown unknown.
      if (f.count > 0 && f.severity_breakdown === null) existing.severity_breakdown = null;
      else if (existing.severity_breakdown !== null && f.severity_breakdown !== null) {
        for (const [sev, c] of Object.entries(f.severity_breakdown)) {
          existing.severity_breakdown[sev] = (existing.severity_breakdown[sev] ?? 0) + c;
        }
      }
      existing.count += f.count;
    }
  }
  return {
    factors: Array.from(merged.values()).sort((a, b) => b.count - a.count).slice(0, n),
    regionsWithoutFactors,
  };
}

export interface MergedWearTrends {
  components: RegionWearComponentEntry[];
  /** Regions left out because their component list is null. */
  regionsWithoutComponents: number;
}

export function mergeWearTrends(rows: RegionWearTrendsEntry[]): MergedWearTrends {
  // Keyed by component id and unit; a null unit is its own key. The key is
  // built as JSON so no unit text can collide with the null one.
  type Accum = {
    component_id: string;
    unit: string | null;
    weighted: number;
    weight: number;
    asset_count: number;
  };
  const acc = new Map<string, Accum>();
  let regionsWithoutComponents = 0;
  for (const row of rows) {
    if (row.components === null) {
      regionsWithoutComponents += 1;
      continue;
    }
    for (const c of row.components) {
      const key = JSON.stringify([c.component_id, c.unit]);
      let a = acc.get(key);
      if (!a) {
        a = { component_id: c.component_id, unit: c.unit, weighted: 0, weight: 0, asset_count: 0 };
        acc.set(key, a);
      }
      a.asset_count += c.asset_count;
      if (c.mean_rul_remaining !== null) {
        a.weighted += c.mean_rul_remaining * c.asset_count;
        a.weight += c.asset_count;
      }
    }
  }
  const components = Array.from(acc.values()).map((a) => ({
    component_id: a.component_id,
    unit: a.unit,
    mean_rul_remaining: a.weight > 0 ? a.weighted / a.weight : null,
    asset_count: a.asset_count,
  }));
  return { components, regionsWithoutComponents };
}
