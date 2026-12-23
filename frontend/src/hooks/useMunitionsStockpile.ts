// =============================================================================
// useMunitionsStockpile -- per-launcher + per-type munitions rollup
// =============================================================================
// Derives Phase 3 munitions inventory from the existing
// asset_capability_state Electric shape. No schema change, no projector
// change: everything lives in the frontend as a running max-seen
// accumulator + a memoized rollup.
//
// KEY DERIVATION
//   * current_ammo  -- read verbatim from the incoming capabilities[].ammo
//   * initial_ammo  -- the MAX current_ammo observed for this
//                      (launcher_asset_id, capability_id) across the
//                      session, tracked in a ref-based Map that survives
//                      re-renders. On the natural firing curve (start high,
//                      drop as missiles fire) this equals the true starting
//                      value; on a reload (current transiently exceeds
//                      previous max) the max bumps up cleanly.
//   * expended      -- max(0, initial_ammo - current_ammo). Guarded against
//                      negatives even though max-seen precludes them.
//   * munition_type -- src/lib/munitionType.ts strips the launcher prefix.
//
// KNOWN LIMITATIONS (call out in the UI)
//   1. Cold-start mid-scenario: if the user loads the page AFTER firing
//      began, max_seen is capped at whatever the current_ammo was at
//      first-observe, so expended reads as 0 until further firing occurs.
//      No auto-fix here; the Reset button + a fresh-scenario workflow
//      are the honest answer.
//   2. Post-flush drift: after a cluster flush the ammo values may
//      transiently be 0 (empty table) before the source republishes
//      capability snapshots. Once new values arrive higher than the
//      ref cache's max, the max bumps up and expended naturally
//      realigns to the new scenario. But if the new scenario starts
//      LOWER than the previous one's max, expended overcounts until
//      the operator clicks Reset.
//   3. No persistence across page reload -- the ref cache lives in
//      component memory. Reload = starts over. Acceptable for demo.
//
// The `reset()` callback zeros the accumulator so the operator can
// realign after a cluster flush or a scenario change.
// =============================================================================
import { useCallback, useMemo, useRef, useState } from 'react';

import { useAllCapabilityState } from './useCapabilityState';
import { extractMunitionType } from '../lib/munitionType';

/** One row per (launcher, capability_id). */
export interface StockpileEntry {
  launcher_asset_id: string;
  capability_id:     string;
  munition_type:     string;
  /** Null when the feed carries no usable ammo reading for this store. */
  current_ammo:      number | null;
  /** Max current_ammo seen so far; null when no reading has been seen. */
  initial_ammo:      number | null;
  /** Null whenever current_ammo is null. */
  expended:          number | null;
}

/** One rollup row per munition_type across the whole fleet. */
export interface MunitionTypeRollup {
  munition_type: string;
  available:     number | null;   // sum of known current_ammo; null when none is known
  expended:      number | null;   // sum of known expended; null when none is known
  initial:       number | null;   // sum of known initial_ammo; null when none is known
  launcher_count: number;  // number of distinct launchers carrying this type
}

export interface MunitionsStockpileResult {
  /** Per-(launcher, capability) rows. */
  entries: StockpileEntry[];
  /** Per-munition-type totals. */
  byType: MunitionTypeRollup[];
  /** Fleet-wide sums. */
  totals: StockpileTotals;
  /** Zero the running max-seen accumulator (post-flush recovery). */
  reset: () => void;
  isLoading: boolean;
  isError:   boolean;
}

export interface StockpileTotals {
  available: number | null;
  expended: number | null;
  initial: number | null;
}

/** Sum of the known values; null when there are none (never a zero). */
function sumKnown(values: Array<number | null>): number | null {
  let sum: number | null = null;
  for (const v of values) if (v != null) sum = (sum ?? 0) + v;
  return sum;
}

/** Ammo as read from the feed: null unless it is a finite number, or a
 *  string that trims to non-empty and parses to a finite number. Booleans,
 *  arrays, objects and blank or non-numeric strings are unknown. */
export function readAmmo(raw: unknown): number | null {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : null;
  if (typeof raw === 'string' && raw.trim() !== '') {
    const n = Number(raw);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

/** Per-munition-type rollup of entries, nulls left out of the sums. */
export function rollupByType(entries: StockpileEntry[]): MunitionTypeRollup[] {
  const groups = new Map<string, StockpileEntry[]>();
  for (const e of entries) {
    const g = groups.get(e.munition_type);
    if (g) g.push(e); else groups.set(e.munition_type, [e]);
  }
  const rows = Array.from(groups, ([munition_type, g]): MunitionTypeRollup => ({
    munition_type,
    available:      sumKnown(g.map((e) => e.current_ammo)),
    expended:       sumKnown(g.map((e) => e.expended)),
    initial:        sumKnown(g.map((e) => e.initial_ammo)),
    launcher_count: g.length,
  }));
  // Largest-stockpile types first (typical operator scan order).
  return rows.sort((a, b) => (b.initial ?? 0) - (a.initial ?? 0) || a.munition_type.localeCompare(b.munition_type));
}

/** Fleet-wide totals over rollup rows; null when no row has a known value. */
export function totalsOf(byType: MunitionTypeRollup[]): StockpileTotals {
  return {
    available: sumKnown(byType.map((r) => r.available)),
    expended:  sumKnown(byType.map((r) => r.expended)),
    initial:   sumKnown(byType.map((r) => r.initial)),
  };
}

/** Cache-key format: `<launcher_asset_id>|<capability_id>`. Pipe is
 *  safe because neither field carries it in customer data (both come
 *  from CamelCase/underscore-joined identifiers). */
function cacheKey(launcherId: string, capId: string): string {
  return `${launcherId}|${capId}`;
}

export function useMunitionsStockpile(): MunitionsStockpileResult {
  const caps = useAllCapabilityState();

  // Running max-seen ammo per (launcher, capability). Ref-based so it
  // survives re-renders without triggering re-computation. Every render
  // consults + updates it before producing the rollup.
  const maxSeenRef = useRef<Map<string, number>>(new Map());

  // Version counter forces useMemo re-execution when reset() runs. Cheap
  // because the memo body is fast anyway.
  const [version, setVersion] = useState(0);

  const reset = useCallback(() => {
    maxSeenRef.current = new Map();
    setVersion((v) => v + 1);
  }, []);

  // Flatten (launcher, capabilities[]) -> entries with derived initial +
  // expended. Update max-seen for each (launcher, cap_id) on the way
  // through -- this is the only mutation, and it's idempotent w.r.t.
  // the same data (Math.max is a fixed point).
  const entries = useMemo<StockpileEntry[]>(() => {
    const out: StockpileEntry[] = [];
    const maxSeen = maxSeenRef.current;
    for (const row of caps.data) {
      const launcherId = row.asset_id;
      for (const store of row.capabilities ?? []) {
        const capId = String(store?.capability_id ?? '');
        // Electric returns numbers as strings sometimes; a missing or
        // non-numeric reading is unknown (null), not an empty store.
        const currentAmmo = readAmmo(store?.ammo);
        const key = cacheKey(launcherId, capId);
        const prevMax = maxSeen.get(key);
        const nextMax = currentAmmo == null
          ? (prevMax ?? null)
          : Math.max(prevMax ?? currentAmmo, currentAmmo);
        if (nextMax != null && nextMax !== prevMax) {
          maxSeen.set(key, nextMax);
        }
        out.push({
          launcher_asset_id: launcherId,
          capability_id:     capId,
          munition_type:     extractMunitionType(capId, launcherId),
          current_ammo:      currentAmmo,
          initial_ammo:      nextMax,
          expended:          currentAmmo == null || nextMax == null ? null : Math.max(0, nextMax - currentAmmo),
        });
      }
    }
    return out;
    // `version` in the dep list forces re-run on reset() -- we
    // intentionally include it even though the loop doesn't reference
    // it directly. eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caps.data, version]);

  const byType = useMemo(() => rollupByType(entries), [entries]);

  const totals = useMemo(() => totalsOf(byType), [byType]);

  return {
    entries,
    byType,
    totals,
    reset,
    isLoading: caps.isLoading,
    isError:   caps.isError,
  };
}

/** Per-launcher slice, for the maintainer-view Munitions Loadout card.
 *  Returns entries filtered to one launcher. Small enough to be an
 *  in-render filter; no need for a separate hook or memo. */
export function stockpileForLauncher(
  entries: StockpileEntry[],
  launcherAssetId: string | null | undefined,
): StockpileEntry[] {
  if (!launcherAssetId) return [];
  return entries.filter((e) => e.launcher_asset_id === launcherAssetId);
}
