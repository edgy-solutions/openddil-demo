// =============================================================================
// ElectricSQL shape-hook foundation (Phase 4b)
// =============================================================================
// Every edge/regional/HQ view reads pipeline state through ElectricSQL
// Shapes — there is no polling, and no Faust HTTP path. The projector
// (openddil-projector) populates the Postgres read-model tables; Electric
// exposes them as Shapes; these hooks subscribe.
//
// Electric quirk this module absorbs: numeric columns come back as STRINGS
// (Electric is precision-conservative), while jsonb columns come back as
// parsed objects. `num()` coerces a known-numeric field; per-table hooks
// use it so components get clean typed data.
// =============================================================================
import { useEffect, useMemo } from 'react';
import { reportShapeError, clearShapeError, classifyShapeError } from '../lib/shapeErrors';
import { isUnlabelable } from '../lib/labeledTables';
import { useShape } from '@electric-sql/react';

// VITE_ELECTRIC_URL is relative ("/electric/v1/shape") for same-origin Helm
// deploys so it works behind any ingress host. The Electric client runs
// `new URL()` on this value, which rejects a relative URL — resolve it
// against the page origin here. An already-absolute value (docker-compose's
// http://localhost:5133/...) passes through unchanged.
const rawElectricUrl =
  import.meta.env.VITE_ELECTRIC_URL ?? 'http://localhost:5133/v1/shape';
export const ELECTRIC_URL = new URL(
  rawElectricUrl,
  window.location.origin,
).toString();

/** Shape-creation param so Electric compacts the log; same as ELECTRIC_COMPACTION in gateway/pep.py
 *  (the gateway sets it itself; this covers deployments without the PEP in front). */
export const COMPACTION_PARAMS = { experimental_compaction: 'true' } as const;

/** Uniform return shape for every OpenDDIL shape hook. */
export interface ShapeResult<T> {
  data: T[];
  isLoading: boolean;
  isError: boolean;
  /** Unix ms of last successful sync; undefined while isLoading. */
  lastSyncedAt?: number;
}

/** Coerce Electric's string-numeric to a number. Empty/null -> fallback. */
export function num(v: unknown, fallback = 0): number {
  if (v === null || v === undefined || v === '') return fallback;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

/**
 * SQL string literal with single quotes escaped — for inlining a
 * controlled value (e.g. an asset_id) directly into an Electric `where`
 * clause.
 *
 * Phase 4c.5 fix: the per-asset hooks previously used Electric's
 * positional-param path (`where: 'asset_id = $1'` + a nested
 * `params: { 1: assetId }` object). That path behaved inconsistently —
 * the where-filtered shapes returned empty in the React client even
 * though the equivalent HTTP request returned data — so the maintainer
 * view showed "No CM state" for assets that demonstrably had it.
 * Inlining a quote-escaped literal is idiomatic for Electric (its docs
 * show literal `where` clauses) and sidesteps the nested-params path
 * entirely. asset_ids come from our own pipeline, not user free-text,
 * but the quote-escaping keeps it injection-safe regardless.
 */
export function sqlLiteral(v: string): string {
  return `'${v.replace(/'/g, "''")}'`;
}

interface TableShapeOptions {
  /** Complete SQL WHERE clause, e.g. `asset_id = 'dis:1:1:4773'`. */
  where?: string;
  /**
   * Start at the live head (`log: 'changes_only'` + `offset: 'now'`) and never
   * replay the shape's history. Rows appear with the first change after
   * subscribe, so use it only for tables rewritten often enough that this wait
   * is acceptable. No snapshot is taken, because the gateway does not pass
   * Electric's subset snapshot params.
   */
  fromNow?: boolean;
  /**
   * The columns Electric sends, and no others. Unset sends every column of
   * the table, including any column added to it later.
   */
  columns?: readonly string[];
}

/**
 * Subscribe to one Postgres table as an Electric Shape. `map` normalises
 * each raw row (string-numeric coercion, jsonb passthrough) into T.
 */
export function useTableShape<T>(
  table: string,
  map: (row: Record<string, any>) => T,
  opts: TableShapeOptions = {},
): ShapeResult<T> {
  const fromNow = opts.fromNow === true;
  const { data, isLoading, isError, lastSyncedAt, error } = useShape({
    url: ELECTRIC_URL,
    params: {
      table,
      ...COMPACTION_PARAMS,
      ...(opts.where ? { where: opts.where } : {}),
      // The client's type asks for an array, which it would quote and join.
      // A plain joined list is the form the element shape sends, and the
      // client passes a string through unchanged.
      ...(opts.columns ? { columns: opts.columns.join(',') as never } : {}),
    },
    // log is a top-level stream option; a params.log is ignored by the client.
    ...(fromNow ? { log: 'changes_only' as const, offset: 'now' as const } : {}),
  });

  // A FAILED FEED IS NOT AN EMPTY ONE, and this is the only place that
  // distinction can be made once for every panel. Reported here rather than
  // rendered here: the hook does not know what a panel wants to show, but
  // it is the one thing every panel passes through, so it is the one place
  // a new panel cannot forget.
  //
  // `unlabelable` vs `transport` vs `session` is decided by
  // classifyShapeError: unlabelable wins on the session's `labeled_tables`
  // (the same list the gateway enforces, so the explanation comes from the
  // authority that made the refusal); otherwise a 401 FetchError means the
  // viewer's session expired, not that transport failed for no reason.
  useEffect(() => {
    const kind = classifyShapeError(isError, error, isUnlabelable(table));
    if (kind) {
      reportShapeError(table, kind);
    } else {
      clearShapeError(table);
    }
    return () => clearShapeError(table);
  }, [table, isError, error]);

  // Mapped once per Electric snapshot, not per render: a fresh array on every
  // render re-fires every effect keyed on it, and any caller that keeps state
  // derived from it during render (useMunitionTrackFeed's hold) would loop.
  const mapped = useMemo(() => ((data ?? []) as Record<string, any>[]).map(map), [data, map]);
  return {
    data: mapped,
    isLoading,
    isError,
    lastSyncedAt,
  };
}

/** A Postgres text[] as Electric returns it (an array, or the brace-string
 *  form some drivers produce). NULL stays null: an unlabelled row is not a
 *  row released to nobody. */
export function parseTextArray(v: unknown): string[] | null {
  if (v === null || v === undefined) return null;
  if (Array.isArray(v)) return v.map(String);
  if (typeof v === 'string') return v.replace(/^\{|\}$/g, '').split(',').filter(Boolean);
  return null;
}
