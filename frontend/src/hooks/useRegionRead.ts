// useRegionRead -- the poll shared by the three region rollup hooks.
// Calls its loader at once and then every 15 s. An answer that arrives after
// unmount is dropped, and the interval is cleared.
//
//   ok     -> data is the answer's regions, lastSyncedAt is when it arrived,
//             reason null
//   error  -> isError, data empty (a figure from an earlier answer is not
//             kept on screen beside an error), reason is the loader's
//   absent -> absent, not an error, data empty, reason "status <n>"
//
// reason is null while loading. When an answer gives a reason that differs
// from the one of the answer before it, one line is logged:
// `region read <name>: <reason>`. The same failure on the next poll logs
// nothing; an ok answer in between resets it. Nothing from an answer's body
// is logged.
import { useEffect, useRef, useState } from 'react';
import type { ShapeResult } from './electric';

export const REGION_READ_REFRESH_MS = 15_000;

export type RegionLoad<T, X extends object> =
  | ({ kind: 'ok'; regions: T[]; rowsLeftOut: number } & X)
  | { kind: 'absent'; status: number }
  | { kind: 'error'; message: string; reason: string };

export type RegionReadState<T, X extends object> = ShapeResult<T> & {
  /** Rows the gateway could not read; they are not in these figures. */
  rowsLeftOut: number;
  /** The route is not offered to this viewer (not an error). */
  absent: boolean;
  /** Why the read gave no figures; null while loading and after an ok answer. */
  reason: string | null;
} & X;

export function useRegionRead<T, X extends object>(
  name: string,
  load: () => Promise<RegionLoad<T, X>>,
  extraEmpty: X,
  pick: (ok: Extract<RegionLoad<T, X>, { kind: 'ok' }>) => X,
): RegionReadState<T, X> {
  const [state, setState] = useState<RegionReadState<T, X>>({
    data: [],
    isLoading: true,
    isError: false,
    rowsLeftOut: 0,
    absent: false,
    reason: null,
    ...extraEmpty,
  });
  const lastReason = useRef<string | null>(null);

  useEffect(() => {
    let live = true;
    const tick = () => {
      void load().then((r) => {
        if (!live) return;
        if (r.kind === 'ok') {
          setState({
            data: r.regions,
            isLoading: false,
            isError: false,
            lastSyncedAt: Date.now(),
            rowsLeftOut: r.rowsLeftOut,
            absent: false,
            reason: null,
            ...pick(r),
          });
          lastReason.current = null;
        } else {
          const reason = r.kind === 'error' ? r.reason : `status ${r.status}`;
          if (reason !== lastReason.current) console.warn(`region read ${name}: ${reason}`);
          lastReason.current = reason;
          setState({
            data: [],
            isLoading: false,
            isError: r.kind === 'error',
            rowsLeftOut: 0,
            absent: r.kind === 'absent',
            reason,
            ...extraEmpty,
          });
        }
      });
    };
    tick();
    const id = setInterval(tick, REGION_READ_REFRESH_MS);
    return () => {
      live = false;
      clearInterval(id);
    };
    // The arguments are module-level constants at each call site, so
    // the poll starts once per mount.
  }, [name, load, extraEmpty, pick]);

  return state;
}
