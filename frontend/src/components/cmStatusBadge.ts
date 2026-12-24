// Labels are domain-anchored to CM (configuration/maintenance records) --
// they must never claim FUNCTIONAL capability, because CM state and
// operational state are separate axes (ADR-0035 class 6). The previous label
// "NOT MISSION CAPABLE" for CONFIG_STATUS_NOT_MISSION_CAPABLE overclaimed
// -- the phrase reads as a functional judgment when the underlying data
// is records-compliance. Stakeholders saw the red "NOT MISSION CAPABLE"
// next to a functionally green radar and concluded the display was
// broken. Fix: "CM:" prefix on every state, plain-language plus no use
// of the word "capable" (that word carries the functional claim).
//
// The words are configuration status accounting terms: the asset's
// as-maintained configuration either conforms to its baseline or
// deviates from it. The stored tokens (CONFIG_STATUS_*) are unchanged;
// the pipeline reads them by name, so only the display maps them.
//
// A critical discrepancy is red, not the amber of a minor one: the two
// are different classes of deviation and must not share a colour.
//
// "No state" is two different facts. hasBaseline says which: an asset
// with no baseline declared is never assessed, and one with a baseline
// but no assessment yet has simply not reported.
export function cmStatusBadge(
  status: string | undefined,
  hasBaseline = false,
): { label: string; cls: string } {
  switch (status) {
    case 'CONFIG_STATUS_IN_COMPLIANCE':
      return { label: 'CONFORMS', cls: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/50' };
    case 'CONFIG_STATUS_MINOR_DISCREPANCY':
      return { label: 'DEVIATES', cls: 'bg-amber-500/20 text-amber-400 border-amber-500/50' };
    case 'CONFIG_STATUS_MAJOR_DISCREPANCY':
      return { label: 'DEVIATES: MAJOR', cls: 'bg-orange-500/20 text-orange-400 border-orange-500/50' };
    case 'CONFIG_STATUS_NOT_MISSION_CAPABLE':
      return { label: 'DEVIATES: CRITICAL', cls: 'bg-rose-500/20 text-rose-400 border-rose-500/50' };
    default:
      return hasBaseline
        ? { label: 'NO CONFIGURATION DATA', cls: 'bg-slate-700/40 text-slate-400 border-slate-600' }
        : { label: 'NO BASELINE DECLARED', cls: 'bg-slate-700/40 text-slate-500 border-slate-700' };
  }
}
