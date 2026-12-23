// Row helpers shared by the ledger-reading cards (inventory rollup and the
// per-launcher loadout card), so both render the same numbers the same way.
import { isAbsent, type Maybe } from '../lib/movePanel';

export function LedgerBadge() {
  return (
    <span
      className="ml-2 text-[9px] tracking-widest px-1.5 py-0.5 border border-emerald-700/50 bg-emerald-900/30 text-emerald-400 uppercase rounded-sm cursor-help"
      title={
        "Effector ledger: effector_launch and effector_resupply replayed in the browser. " +
        "Loaded is the declared load from the deployment; remaining = loaded - expended. " +
        "A launcher with no declared load has no remaining figure."
      }
    >
      LEDGER
    </span>
  );
}

export function numOrDash(m: Maybe<number>) {
  return isAbsent(m)
    ? <span className="text-slate-600 cursor-help" title={m.absent}>—</span>
    : <>{m.value}</>;
}
