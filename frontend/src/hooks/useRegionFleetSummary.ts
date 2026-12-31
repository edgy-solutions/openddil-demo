// useRegionFleetSummary -- reads GET /region/fleet-summary (one combined
// entry per region) and polls it every 15 s.
//
// The gateway combines the releasability-class partials this subject may see
// (the classes partition the contributors, so counts add exactly) and says,
// per region, how many partials it combined (partial_count) and how many rows
// it could not read (rows_left_out). Nothing is summed here.
//
// A count may be null: a region whose rows were all left out is served with
// partial_count 0 and null counts. Null is unknown, never zero.
import { loadRegionFleetSummary, type RegionFleetEntry } from '../lib/regionReads';
import { useRegionRead, type RegionReadState } from './useRegionRead';

export type RegionFleetSummary = RegionFleetEntry;

const NO_EXTRA = {};
const pickNothing = () => NO_EXTRA;
const load = () => loadRegionFleetSummary();

export function useRegionFleetSummary(): RegionReadState<RegionFleetSummary, object> {
  return useRegionRead('fleet summary', load, NO_EXTRA, pickNothing);
}
