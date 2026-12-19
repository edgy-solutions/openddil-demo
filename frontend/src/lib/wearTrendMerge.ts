// Merges per-class region_wear_trends partials into one row per region.
//
// Rows are keyed by (component_id, unit), the mixed-unit handling rule (Q3):
// the same component_id can arrive in different units, and a mean across
// units means nothing. Keying on component_id alone folded, say, an hours
// row and a cycles row into one number.
//
// The mean is WEIGHTED by asset_count, not a mean of means: averaging the
// averages would let a class of one asset outweigh a class of thirteen.
// Each partial carries its own asset_count so this merge is possible.

export interface ComponentWearTrend {
  component_id: string;
  unit: string;
  mean_rul_remaining: number;
  asset_count: number;
}

export interface RegionWearTrends {
  region_id: string;
  components: ComponentWearTrend[];
  observed_at: string | null;
  /** True when more than one class partial was merged. The means below are
   *  then WEIGHTED across partials — exact only because each partial carries
   *  its own asset_count. Render the flag anyway: a weighted mean of
   *  truncated per-class component sets can still be missing components that
   *  appear in neither partial's list. */
  merged_lossy: boolean;
  partial_count: number;
}

function componentKey(c: ComponentWearTrend): string {
  // NUL cannot appear in either field, so the pair stays unambiguous.
  return `${c.component_id}\u0000${c.unit}`;
}

export function mergeWearTrendPartials(partials: RegionWearTrends[]): RegionWearTrends[] {
  const byRegion = new Map<string, RegionWearTrends>();
  for (const p of partials) {
    const acc = byRegion.get(p.region_id);
    if (!acc) {
      byRegion.set(p.region_id, { ...p, components: p.components.map((c) => ({ ...c })), partial_count: 1, merged_lossy: false });
      continue;
    }
    const idx = new Map(acc.components.map((c) => [componentKey(c), c]));
    for (const c of p.components) {
      const key = componentKey(c);
      const hit = idx.get(key);
      if (!hit) { const copy = { ...c }; acc.components.push(copy); idx.set(key, copy); continue; }
      const total = hit.asset_count + c.asset_count;
      hit.mean_rul_remaining = total > 0
        ? (hit.mean_rul_remaining * hit.asset_count + c.mean_rul_remaining * c.asset_count) / total
        : 0;
      hit.asset_count = total;
    }
    acc.partial_count += 1;
    acc.merged_lossy = true;
    if (p.observed_at && (!acc.observed_at || p.observed_at < acc.observed_at)) {
      acc.observed_at = p.observed_at;
    }
  }
  return Array.from(byRegion.values());
}
