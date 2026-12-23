// A ledger number, or a dash with the reason when the value is absent. Shared by
// the ledger-reading cards; kept apart from the badge so each file exports one
// kind of thing.
import { isAbsent, type Maybe } from '../lib/movePanel';

export function numOrDash(m: Maybe<number>) {
  return isAbsent(m)
    ? <span className="text-slate-600 cursor-help" title={m.absent}>—</span>
    : <>{m.value}</>;
}
