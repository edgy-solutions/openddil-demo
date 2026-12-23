// useRegionRead -- the poll shared by the three region rollup hooks.
// Calls its loader at once and then every 15 s. An answer that arrives after
// unmount is dropped, and the interval is cleared.
//
//   ok     -> data is the answer's regions, lastSyncedAt is when it arrived
//   error  -> isError, data empty (a figure from an earlier answer is not
//             kept on screen beside an error)
//   absent -> absent, not an error, data empty
import { useEffect, useState } from 'react';
import type { ShapeResult } from './electric';

export const REGION_READ_REFRESH_MS = 15_000;

export type RegionLoad<T, X extends object> =
  | ({ kind: 'ok'; regions: T[]; rowsLeftOut: number } & X)
  | { kind: 'absent' }
  | { kind: 'error'; message: string };

export type RegionReadState<T, X extends object> = ShapeResult<T> & {
  /** Rows the gateway could not read; they are not in these figures. */
  rowsLeftOut: number;
  /** The route is not offered to this viewer (not an error). */
  absent: boolean;
} & X;

export function useRegionRead<T, X extends object>(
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
    ...extraEmpty,
  });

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
            ...pick(r),
          });
        } else {
          setState({
            data: [],
            isLoading: false,
            isError: r.kind === 'error',
            rowsLeftOut: 0,
            absent: r.kind === 'absent',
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
    // The three arguments are module-level constants at each call site, so
    // the poll starts once per mount.
  }, [load, extraEmpty, pick]);

  return state;
}
