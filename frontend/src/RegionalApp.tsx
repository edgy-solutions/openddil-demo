// =============================================================================
// RegionalApp — the regional view (AOR fleet rollup)
// =============================================================================
// Phase 6c.1 rewrite. Was reading the global flat-pool via useAllLogistics-
// Status / useAllCmState and grouping client-side via fleetAggregates.ts
// (topConstrainingFactors, cmComplianceSummary). Now reads the per-region
// rolled-up topics that faust-regional emits (region_fleet_summary,
// region_top_factors, region_wear_trends), scoped to a pulldown-selected
// region.
//
// Pulldown is the dev/demo mechanism for what production auth-context
// will do — a regional officer is fixed-to-their-region by their role,
// not by URL param. Pulldown writes ?region=region-NN so reloads /
// shared links land on the same scope. No animated transition on this
// pulldown (regional pulldown has no production analog; the maintainer
// pulldown's "FOB transport" animation is owned by §C.3 — see follow-up
// #15 for the asymmetry rationale).
//
// AorAssetList stays per-asset (the picker needs per-asset granularity;
// aggregator outputs are region-level). Region-scoped via
// useFleetAssetsForRegion.
//
// The 3D RegionalSustainmentPosture remains DEMO_MOCK (synthetic theater
// positions — real geo projection deferred per ADR-0017). Not in §C.1
// scope.
import { useState, useEffect, useMemo } from 'react';
import { useLinkControl } from './hooks/useLinkControl';
import { useSession } from './hooks/useSession';
import ReportsPane from './components/ReportsPane';
import RegionalHeader from './components/regional/RegionalHeader';
import RegionalSustainmentPosture from './components/regional/RegionalSustainmentPosture';
import WorkOrders from './components/regional/WorkOrders';
import TacticalRuleBuilder from './components/regional/TacticalRuleBuilder';
import AssetDeepDive from './components/regional/AssetDeepDive';
import EngagementWatchlist from './components/regional/EngagementWatchlist';
import MunitionsInventory from './components/hq/MunitionsInventory';
import AlertFeed from './components/AlertFeed';
import ScopeControl from './components/ScopeControl';
import {
  useFleetAssetsForRegion,
  useAllLogisticsStatus,
  useAllCapabilityState,
  useRegionFleetSummary,
  useRegionTopFactors,
  useRegionWearTrends,
  useTacticalEvents,
  type RegionFleetSummary,
  type RegionTopFactors,
  type RegionWearTrends,
} from './hooks';
import { makeAssetClassifier } from './lib/assetClass';
import { useMunitionLaunches } from './hooks/useEffectorLaunches';
import {
  aorAssetList,
  severityHeatClass,
  shortSeverity,
} from './lib/fleetAggregates';
import { assetCallsign } from './lib/assetLabel';
import {
  NO_FIGURE, NO_READABLE_ROWS, REGION_READ_ABSENT, REGION_READ_ERROR, REGION_READ_LOADING, UNIT_NOT_STATED, figure,
  rowsNamingNoRegion, rowsNamingNoRegionText, type PanelRead,
} from './lib/regionFormat';
import RowsLeftOutNote from './components/RowsLeftOutNote';
import {
  POSTURE_ORDER, countPosture, postureClass, postureLabel, postureText, usePostureClock,
} from './lib/posture';
import { deployment } from './deployment';
import { UnitMovePanels } from './components/MovePanel';
import { acceptRegionParam, healRegion } from './lib/regionScope';
import { SubtreeScopeLabel } from './components/SubtreeScopeLabel';

/** Pick the initial selected region on first mount.
 *
 * Priority order:
 *   1. ?region= URL param (deep-link / shared-link case)
 *   2. First FOB-declared region alphabetically (always available since
 *      loadDeployment() awaits before mount — see main.tsx)
 *   3. null (only when no FOBs are configured — OSS default install)
 *
 * #2 is the key change: pre-fix the picker defaulted from
 * region_fleet_summary which the aggregator populates asynchronously,
 * leaving cold-start with an empty dropdown AND a null-selectedRegion
 * fallback that fetches all assets. Using FOBs means the dropdown lands
 * on a real region from the first paint, no "show everything" window.
 */
/** The region this instance opens on. The tier's configured scope wins over
 *  the URL parameter, for the reason given on MaintainerApp's equivalent:
 *  at a tier node the config is a statement of identity, and a query
 *  parameter must not repoint a tier's UI at a different tier. */
function initialRegion(tierScopeValue?: string | null): string | null {
  if (tierScopeValue) return tierScopeValue;
  const fobRegions = Array.from(new Set(
    deployment().fobs
      .map((f) => f.region_id)
      .filter((r): r is string => !!r && r !== 'region-unspecified'),
  )).sort();
  const param = new URLSearchParams(window.location.search).get('region');
  return acceptRegionParam(param, fobRegions) ?? fobRegions[0] ?? null;
}

// --- panels ----------------------------------------------------------------

function RegionPulldown({
  available, selected, onSelect, scopeLabel = 'Region scope', emptyLabel = 'no regions observed yet',
}: {
  available: string[];
  selected: string | null;
  onSelect: (regionId: string) => void;
  /** SELECTION IS BY SHAPE, NEVER BY NAME (lib/tierShape). An INTERMEDIATE
   *  scopes over its SUBTREE — the children it rolls up — while the root
   *  scopes over regions. Rendering "Region scope / no regions observed yet"
   *  on a region put the root's selector on a tier that is one region and
   *  has none beneath it: a control offering a choice that does not exist at
   *  this tier, which reads as missing data rather than as a wrong control. */
  scopeLabel?: string;
  emptyLabel?: string;
}) {
  // Visually unobtrusive — dev infrastructure, not narrative payoff. The
  // maintainer pulldown (§C.2) will be more prominent because it IS the
  // demo payoff (FOB transport). Asymmetry documented in follow-up #15.
  return (
    <ScopeControl
      variant="compact"
      label={scopeLabel}
      available={available}
      selected={selected}
      onSelect={onSelect}
      emptyText={emptyLabel}
    />
  );
}

function AorAssetList({
  fleet, logistics, selectedId, onSelect,
}: {
  fleet: ReturnType<typeof useFleetAssetsForRegion>['data'];
  logistics: ReturnType<typeof useAllLogisticsStatus>['data'];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const rows = useMemo(() => aorAssetList(fleet, logistics), [fleet, logistics]);
  const nowMs = usePostureClock();
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        AOR Assets ({rows.length})
      </h2>
      <div className="space-y-1 max-h-40 overflow-y-auto pr-1">
        {rows.length === 0 && (
          <div className="text-xs text-slate-500">
            No assets in this region.
          </div>
        )}
        {rows.map((r) => {
          const callsign = assetCallsign(r);
          return (
            <button
              key={r.asset_id}
              onClick={() => onSelect(r.asset_id)}
              title={r.asset_id}
              className={`w-full flex items-center justify-between gap-2 text-left text-xs px-2 py-1 border rounded-sm transition-colors ${severityHeatClass(r.severity)} ${selectedId === r.asset_id ? 'ring-1 ring-cyan-400' : ''}`}
            >
              <span className="min-w-0 flex-1">
                <span className="block truncate">{r.asset_id}</span>
                {callsign && <span className="block truncate opacity-60">{callsign}</span>}
              </span>
              <span className="flex items-center gap-1 shrink-0">
                <span
                  className={`text-[9px] px-1 py-px rounded-sm border ${postureClass(r.posture_status)}`}
                  data-testid={`posture-${r.asset_id}`}
                >
                  {postureText(r.posture_status, r.posture_since, nowMs)}
                </span>
                <span className="text-[9px] font-bold">{shortSeverity(r.severity)}</span>
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

function RegionFleetBuckets({
  row, fleet, read,
}: {
  row: RegionFleetSummary | undefined;
  fleet: ReturnType<typeof useFleetAssetsForRegion>['data'];
  read: PanelRead;
}) {
  // Replaces the old CmComplianceSummary panel. Severity buckets here are
  // the WORST-of(logistics, cm) combined buckets the aggregator computes
  // — semantic shift from the pre-§C.1 cm-only buckets, but matches the
  // regional commander's "how many assets in what condition" question
  // rather than "how many in each cm discrepancy level" (CM-specialist's
  // question; not the regional officer's).
  // Posture counts come from the asset rows, not the aggregator rollup, so
  // they render even before the first rollup arrives.
  const posture = useMemo(() => countPosture(fleet), [fleet]);
  const noRows = !!row && row.partial_count === 0;
  const count = (n: number | null) => (noRows ? NO_FIGURE : figure(n));
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Fleet Severity (region)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="region-fleet-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="region-fleet-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="region-fleet-error">
          {REGION_READ_ERROR}
        </div>
      ) : !row ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no region rollup observed yet
        </div>
      ) : (
        <div className="space-y-1 text-xs">
          <div className="flex justify-between">
            <span className="text-emerald-300">nominal</span>
            <span className="text-slate-200 font-bold">{count(row.nominal)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-amber-300">degraded</span>
            <span className="text-slate-200 font-bold">{count(row.degraded)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-orange-300">critical</span>
            <span className="text-slate-200 font-bold">{count(row.critical)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-red-300">non-operational</span>
            <span className="text-slate-200 font-bold">{count(row.non_operational)}</span>
          </div>
          <div className="flex justify-between border-t border-slate-800 pt-1">
            <span className="text-slate-400">assets</span>
            <span className="text-slate-200 font-bold">{count(row.asset_count)}</span>
          </div>
          {noRows && (
            <div className="text-[10px] text-slate-500" data-testid="region-fleet-no-rows">
              {NO_READABLE_ROWS}
            </div>
          )}
          <RowsLeftOutNote n={row.rows_left_out} testId="region-fleet-row-left-out" />
        </div>
      )}
      <RowsLeftOutNote
        n={rowsNamingNoRegion(read.rowsLeftOut, read.data)}
        text={rowsNamingNoRegionText}
        testId="region-fleet-rows-no-region"
      />
      <div className="space-y-1 text-xs border-t border-slate-800 mt-2 pt-2">
        {POSTURE_ORDER.map((s) => (
          <div key={s} className="flex justify-between">
            <span className="text-slate-400">{postureLabel(s).toLowerCase()}</span>
            <span
              className="text-slate-200 font-bold"
              data-testid={`posture-count-${s}`}
            >
              {posture[s]}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

function TopFactors({ row, read }: { row: RegionTopFactors | undefined; read: PanelRead }) {
  const noRows = !!row && row.partial_count === 0;
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Top Constraining Factors (region)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="region-factors-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="region-factors-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="region-factors-error">
          {REGION_READ_ERROR}
        </div>
      ) : noRows || (row && row.factors === null) ? (
        <div className="text-xs text-slate-500" data-testid="region-factors-no-rows">
          {NO_FIGURE} {NO_READABLE_ROWS}
        </div>
      ) : !row || !row.factors || row.factors.length === 0 ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no factors observed yet
        </div>
      ) : (
        <div className="space-y-1">
          {row.factors.map((f) => (
            <div key={f.factor_id} className="flex items-center justify-between text-xs">
              <span className="text-slate-300">{f.factor_id}</span>
              <span className="text-[10px] px-1.5 py-0.5 rounded-sm border border-slate-700 text-slate-300">
                {f.count} asset{f.count === 1 ? '' : 's'}
              </span>
            </div>
          ))}
        </div>
      )}
      {row && <RowsLeftOutNote n={row.rows_left_out} testId="region-factors-row-left-out" />}
      <RowsLeftOutNote
        n={rowsNamingNoRegion(read.rowsLeftOut, read.data)}
        text={rowsNamingNoRegionText}
        testId="region-factors-rows-no-region"
      />
    </div>
  );
}

function WearTrends({ row, read }: { row: RegionWearTrends | undefined; read: PanelRead }) {
  const noRows = !!row && row.partial_count === 0;
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Wear Trends (region)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="region-wear-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="region-wear-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="region-wear-error">
          {REGION_READ_ERROR}
        </div>
      ) : noRows || (row && row.components === null) ? (
        <div className="text-xs text-slate-500" data-testid="region-wear-no-rows">
          {NO_FIGURE} {NO_READABLE_ROWS}
        </div>
      ) : !row || !row.components || row.components.length === 0 ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no wear components observed yet
        </div>
      ) : (
        <div className="space-y-1 text-xs font-mono">
          {row.components.map((c) => (
            <div
              key={JSON.stringify([c.component_id, c.unit])}
              className="flex items-center justify-between"
            >
              <span className="text-slate-300">
                {c.component_id}
                <span className="text-slate-500"> ({c.unit ?? UNIT_NOT_STATED})</span>
              </span>
              <span className="text-slate-200">
                mean RUL {c.mean_rul_remaining === null ? NO_FIGURE : c.mean_rul_remaining.toFixed(1)}
                <span className="text-slate-500"> · {c.asset_count} asset{c.asset_count === 1 ? '' : 's'}</span>
              </span>
            </div>
          ))}
        </div>
      )}
      {row && <RowsLeftOutNote n={row.rows_left_out} testId="region-wear-row-left-out" />}
      <RowsLeftOutNote
        n={rowsNamingNoRegion(read.rowsLeftOut, read.data)}
        text={rowsNamingNoRegionText}
        testId="region-wear-rows-no-region"
      />
    </div>
  );
}

// --- app -------------------------------------------------------------------

/** The tier's own scope, when this instance is a tier node's UI rather than
 *  the demo shell. Null in the shell, where the operator picks a scope
 *  instead of being one. */
interface TierScopedProps { tierScopeValue?: string | null; onOpenHq?: () => void }

export default function RegionalApp({ tierScopeValue = null, onOpenHq }: TierScopedProps) {
  const session = useSession();
  // Sourced from the proxy's own state (hooks/useLinkControl), not
  // invented client-side -- see MaintainerApp for the same change. One
  // listing covers this hub's own uplink and its direct children's.
  const linkControl = useLinkControl();
  const [isRuleEditorOpen, setIsRuleEditorOpen] = useState(false);
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(null);
  const [severityFilter, setSeverityFilter] = useState<string>('ALL');
  const [selectedRegion, setSelectedRegion] = useState<string | null>(
    () => initialRegion(tierScopeValue),
  );

  // Pipeline data — ElectricSQL Shapes.
  const fleetSummary = useRegionFleetSummary();
  const topFactors = useRegionTopFactors();
  const wearTrends = useRegionWearTrends();
  const fleetRaw = useFleetAssetsForRegion(selectedRegion);
  const allCapability = useAllCapabilityState();
  const munitionLaunches = useMunitionLaunches();
  // Filter fired-and-in-flight MUNITION-class rows out of the region-
  // scoped fleet before ANY downstream consumer sees them. Same rule
  // MaintainerApp applies to its picker: a missile in flight isn't a
  // drillable asset -- no CM state, no wear trend, no maintenance
  // affordance -- so an operator-facing "assets in this AOR" list
  // shouldn't include them. In-flight engagement activity surfaces
  // instead through the RegionalSustainmentPosture header IN FLIGHT
  // ticker (kept separate from the hardware count).
  const fleet = useMemo(() => {
    const classify = makeAssetClassifier(allCapability.data, munitionLaunches.data);
    const kept = fleetRaw.data.filter((a) => {
      const cls = classify(a);
      return cls !== 'MUNITION';
    });
    return {
      data: kept,
      isLoading: fleetRaw.isLoading || allCapability.isLoading,
      isError:   fleetRaw.isError   || allCapability.isError,
    };
  }, [fleetRaw.data, fleetRaw.isLoading, fleetRaw.isError,
      allCapability.data, allCapability.isLoading, allCapability.isError,
      munitionLaunches.data]);
  // Per-asset logistics still needed for AorAssetList severity coloring
  // (aggregator outputs are region-level; the picker is per-asset).
  const logistics = useAllLogisticsStatus();
  const events = useTacticalEvents(50);

  // Late-arriving default — safety net for the case where deployment.fobs
  // was empty at mount (OSS default install) and selectedRegion stayed
  // null. If the aggregator later produces a region_id, lock the picker
  // onto that. When FOBs are configured (typical), initialRegion() already
  // resolved selectedRegion at mount and this useEffect is dormant.
  // Also heals a selection (e.g. a stale ?region= link) that matches no
  // declared or observed region.
  useEffect(() => {
    const observed = fleetSummary.data
      .map((r) => r.region_id)
      .filter((r): r is string => !!r && r !== 'region-unspecified')
      .sort();
    if (!selectedRegion) {
      if (observed.length > 0) setSelectedRegion(observed[0]);
      return;
    }
    const fobRegions = deployment().fobs
      .map((f) => f.region_id)
      .filter((r): r is string => !!r && r !== 'region-unspecified');
    // A tier's configured scope is its identity; never heal it away.
    if (tierScopeValue) return;
    const healed = healRegion(selectedRegion, fobRegions, observed);
    if (healed) setSelectedRegion(healed);
  }, [fleetSummary.data, selectedRegion, tierScopeValue]);

  // Keep ?region= in sync so reload / shared link lands on the same scope.
  useEffect(() => {
    if (!selectedRegion) return;
    const url = new URL(window.location.href);
    url.searchParams.set('region', selectedRegion);
    window.history.replaceState(null, '', url);
  }, [selectedRegion]);

  // DDIL link sever/restore now happens only from the user's own
  // toggle, inside useLinkControl's set() — see hooks/useLinkControl.ts. No
  // effect here re-POSTs a commanded state on mount.

  const filteredEvents = useMemo(() => {
    if (severityFilter === 'ALL') return events.data;
    return events.data.filter((e) => (e.severity ?? '').toUpperCase().includes(severityFilter));
  }, [events.data, severityFilter]);

  // Pulldown options: union of FOB-declared regions (always available
  // immediately on mount via deployment().fobs) and aggregator-observed
  // regions (might surface region_ids not declared in deployment.json —
  // defensive against config drift). FOB list is the dominant source on
  // cold start; aggregator list catches up asynchronously and is merged
  // in once available.
  // WHAT THIS TIER SCOPES OVER IS DECIDED BY ITS SHAPE, not by its name.
  // An intermediate rolls up a subtree, so its scope selector offers the
  // CHILDREN it aggregates; the root offers regions. Derived from the assets
  // this subject can actually see, so the selector never offers a scope whose
  // contents would come back empty for them.
  // `deployment().tier`, not `this_tier`. The first draft used a field name
  // that does not exist; `tier` is optional on Deployment, so optional
  // chaining made it type-check and evaluate to undefined forever — the
  // selector would have kept the root's shape on every tier and nothing
  // would have failed. A wrong accessor that compiles is the frontend's
  // version of a check that only reports success.
  const thisTier = deployment().tier;
  const isIntermediate = thisTier?.has_children === true && !!thisTier?.parent;

  const availableRegions = useMemo(() => {
    if (isIntermediate) {
      return Array.from(new Set(
        // fleet is { data, isLoading, isError } -- the shape that lets a panel
        // tell a failed request from an empty fleet. Reading .map off the
        // wrapper compiled as unknown[] and broke the frontend image build
        // from 2026-09-09 to 2026-09-18, during which the published image
        // silently stayed nine days behind the committed source.
        fleet.data.map((a) => a.edge_id).filter((e): e is string => !!e && e !== 'edge-unspecified'),
      )).sort();
    }
    const fobRegions = deployment().fobs
      .map((f) => f.region_id)
      .filter((r): r is string => !!r && r !== 'region-unspecified');
    const observedRegions = fleetSummary.data
      .map((r) => r.region_id)
      .filter((r): r is string => !!r && r !== 'region-unspecified');
    return Array.from(new Set([...fobRegions, ...observedRegions])).sort();
  }, [fleetSummary.data, fleet, isIntermediate]);

  // Per-region rows (extracted once, fed to panels).
  const scopedFleetSummary = useMemo(
    () => fleetSummary.data.find((r) => r.region_id === selectedRegion),
    [fleetSummary.data, selectedRegion],
  );
  const scopedTopFactors = useMemo(
    () => topFactors.data.find((r) => r.region_id === selectedRegion),
    [topFactors.data, selectedRegion],
  );
  const scopedWearTrends = useMemo(
    () => wearTrends.data.find((r) => r.region_id === selectedRegion),
    [wearTrends.data, selectedRegion],
  );

  // Launcher-id set for the region-scoped MunitionsInventory panel.
  // Every LAUNCHER-class asset in the (already region-filtered)
  // hardware fleet contributes its asset_id. It scopes only the
  // second-source (weapons-capability) block of MunitionsInventory;
  // the effector ledger is scoped by regionId instead.
  const regionLauncherIds = useMemo(() => {
    const launcherIds = new Set(allCapability.data.map((c) => c.asset_id));
    const set = new Set<string>();
    for (const a of fleet.data) {
      if (launcherIds.has(a.asset_id)) set.add(a.asset_id);
    }
    return set;
  }, [fleet.data, allCapability.data]);

  return (
    <div className="font-mono h-full flex flex-col overflow-hidden bg-slate-950 text-slate-200">
      <RegionalHeader
        linkControl={linkControl}
        setIsRuleEditorOpen={setIsRuleEditorOpen}
      />

      {/* Pulldown — dev/demo mechanism. Visually unobtrusive per the
          regional-vs-maintainer asymmetry; see follow-up #15. */}
      <div className="px-4 py-1 border-b border-slate-800 bg-slate-900/50">
        {isIntermediate ? (
          <SubtreeScopeLabel
            tiers={availableRegions}
            emptyText="no child tiers observed yet"
          />
        ) : (
          <RegionPulldown
            scopeLabel="Region scope"
            emptyLabel="no regions observed yet"
            available={availableRegions}
            selected={selectedRegion}
            onSelect={setSelectedRegion}
          />
        )}
      </div>

      <main className="flex-1 grid grid-cols-3 grid-rows-[minmax(0,1fr)] gap-4 p-4 pt-2 overflow-hidden min-h-0">
        <RegionalSustainmentPosture
          onOpenHq={onOpenHq}
          regionId={selectedRegion}
          linkControl={linkControl}
          aorAssetCount={fleet.data.length}
          selectedAssetId={selectedAssetId}
          onAssetSelect={(id) => setSelectedAssetId(id)}
        />

        {/* Explicit viewport-bounded max-h on the scroll pane: the grid-
            rows + min-h-0 chain empirically did not constrain it to the
            viewport on its own (panels overflowed past the fold with no
            scrollbar). The calc bypasses the chain — 180px = Root dev
            nav bar (h-10 = 40px) + RegionalHeader (~92px) + EdgePulldown
            bar (~37px) with slop. 100vh inside the calc references the
            actual viewport, NOT the role-view's allocated space, so the
            nav bar must be subtracted here even though RegionalApp
            itself doesn't render it. */}
        <div className="col-span-1 flex flex-col gap-4 overflow-hidden min-h-0 max-h-[calc(100vh-180px)]">
          {selectedAssetId ? (
            <AssetDeepDive assetId={selectedAssetId} onClose={() => setSelectedAssetId(null)} />
          ) : (
            <div className="flex-1 flex flex-col gap-4 overflow-y-auto pr-2 pb-4 min-h-0">
              <AorAssetList
                fleet={fleet.data}
                logistics={logistics.data}
                selectedId={selectedAssetId}
                onSelect={setSelectedAssetId}
              />
              {/* ADR-0058 3a's reports pane, with the region note. */}
              <ReportsPane role={session.role} tierInstance="intermediate" />
              <UnitMovePanels tierKind="region" />
              {/* Region-scoped munitions rollup by type. Same component
                  as the HQ panel; regionId restricts the effector ledger
                  to launchers in the selected AOR, and launcherIdFilter
                  restricts the second-source capability block. */}
              <MunitionsInventory
                regionId={selectedRegion ?? undefined}
                title={`Munitions Inventory (${(selectedRegion ?? '—').toUpperCase()})`}
                launcherIdFilter={regionLauncherIds}
              />
              <RegionFleetBuckets row={scopedFleetSummary} fleet={fleet.data} read={fleetSummary} />
              <EngagementWatchlist regionId={selectedRegion} />
              <TopFactors row={scopedTopFactors} read={topFactors} />
              <WearTrends row={scopedWearTrends} read={wearTrends} />
              <WorkOrders />
              <div>
                <div className="flex items-center gap-2 mb-1">
                  <span className="text-[10px] text-slate-500 uppercase tracking-wider">Severity filter</span>
                  <select
                    value={severityFilter}
                    onChange={(e) => setSeverityFilter(e.target.value)}
                    className="bg-slate-800 border border-slate-700 text-slate-300 text-[10px] rounded px-1 py-0.5"
                  >
                    <option value="ALL">All</option>
                    <option value="CRITICAL">Critical</option>
                    <option value="DEGRADED">Degraded</option>
                    <option value="MAJOR">Major</option>
                  </select>
                </div>
                <AlertFeed events={filteredEvents} isLoading={events.isLoading} />
              </div>
            </div>
          )}
        </div>
      </main>

      <TacticalRuleBuilder isOpen={isRuleEditorOpen} onClose={() => setIsRuleEditorOpen(false)} />
    </div>
  );
}
