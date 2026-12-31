// useRegionWearTrends -- reads GET /region/wear-trends (one combined entry
// per region) and polls it every 15 s.
//
// Components are keyed by (component_id, unit): the same component in two
// units is two lines and is never averaged across units, and a component with
// no unit (null) is its own line. The gateway computes the weighted means.
//
// A mean may be null (nothing to weigh it by), a unit may be null, and
// `components` is null for a region whose rows were all left out. Null is
// unknown, never zero or an empty string.
//
// ASYMMETRIC COVERAGE: faust-regional aggregates from derived-sustainment
// only. The asset-telemetry-windows path is wired in the fan-in envelope but
// does not drive emissions. Consumers see derived-only wear trends.
import { loadRegionWearTrends, type RegionWearComponentEntry, type RegionWearTrendsEntry } from '../lib/regionReads';
import { useRegionRead, type RegionReadState } from './useRegionRead';

export type ComponentWearTrend = RegionWearComponentEntry;
export type RegionWearTrends = RegionWearTrendsEntry;

const NO_EXTRA = {};
const pickNothing = () => NO_EXTRA;
const load = () => loadRegionWearTrends();

export function useRegionWearTrends(): RegionReadState<RegionWearTrends, object> {
  return useRegionRead('wear trends', load, NO_EXTRA, pickNothing);
}
