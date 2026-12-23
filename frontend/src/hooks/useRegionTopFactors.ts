// useRegionTopFactors -- reads GET /region/top-factors (one combined entry
// per region) and polls it every 15 s.
//
// The gateway merges the per-class lists. Counts of factors that appear are
// exact; the ranking and the tail are not, because each partial was cut to
// its top N where it was written. The answer says so with factorsMayBeCut,
// and a region merged from more than one partial has merged_lossy set.
//
// `factors` is null for a region whose rows were all left out, and a factor's
// severity_breakdown is null when it is not known. Null is unknown, never an
// empty list or an empty object.
import { loadRegionTopFactors, type RegionFactorEntry, type RegionTopFactorsEntry } from '../lib/regionReads';
import { useRegionRead, type RegionReadState } from './useRegionRead';

export type RegionFactor = RegionFactorEntry;
export type RegionTopFactors = RegionTopFactorsEntry;

type Extra = { factorsMayBeCut: boolean };
const EMPTY: Extra = { factorsMayBeCut: false };
const pick = (ok: { factorsMayBeCut: boolean }): Extra => ({ factorsMayBeCut: ok.factorsMayBeCut });
const load = () => loadRegionTopFactors();

export function useRegionTopFactors(): RegionReadState<RegionTopFactors, Extra> {
  return useRegionRead<RegionTopFactors, Extra>('top factors', load, EMPTY, pick);
}
