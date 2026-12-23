// =============================================================================
// HqApp — the HQ view (enterprise fleet analytics)
// =============================================================================
// Phase 6c.1 rewrite. Was client-side group-by over the global flat pool
// (cmComplianceSummary / logisticsSeveritySummary / wearTrendRollup).
// Now sums faust-regional's per-region aggregates (region_fleet_summary /
// region_top_factors / region_wear_trends) across all regions to produce
// the theater-level rollup. With 2 regions, sum-of-regions is right-sized
// for client-side aggregation — see follow-up #12 for the at-scale
// (10+ regions) trade-off and three named mitigations.
//
// Semantic shift worth naming: pre-§C.1 FleetReadiness showed a 2-column
// "CM status / Logistics severity" split (CM-specialist's question +
// logistics-specialist's question). Post-§C.1 it shows the unified
// severity buckets (nominal/degraded/critical/non_operational) the
// aggregator computes as WORST-of(logistics, cm). This matches the
// theater commander's "how many assets in what condition" question
// rather than the two-specialty-split. The disambiguated specialty
// views still live in ConfigurationPosture (CM) and EdgeAttribution
// (per-edge); we lost no information, we re-framed the headline.
//
// Phase 4c.5: the WAN-cut demo is REAL (one proxy per link, edge-buffer
// monitor, freeze overlay — unchanged in §C.1).
import { useEffect, useMemo, useState } from 'react';
import { useLinkControl } from './hooks/useLinkControl';
import HqHeader from './components/hq/HqHeader';
import HqFreezeOverlay from './components/hq/HqFreezeOverlay';
import TheaterReadinessPosture from './components/hq/TheaterReadinessPosture';
import HqDigitalTwin from './components/hq/HqDigitalTwin';
import HqWorkOrders from './components/hq/HqWorkOrders';
import ReleasedRecordsPane from './components/releasability/ReleasedRecordsPane';
import EgressAdmissionPane from './components/releasability/EgressAdmissionPane';
import { deployment } from './deployment';
import EdgeAttribution from './components/hq/EdgeAttribution';
import { UnitMovePanels } from './components/MovePanel';
import RegionFleetSummary from './components/hq/RegionFleetSummary';
import ArrivalsSummary from './components/hq/ArrivalsSummary';
import MunitionsInventory from './components/hq/MunitionsInventory';
import {
  useAllCmState,
  useFleetAssets,
  useClassifiedFleet,
  useLinkStatus,
  useRegionFleetSummary,
  useRegionTopFactors,
  useRegionWearTrends,
} from './hooks';
import { sumFleetBuckets, mergeTopFactors, mergeWearTrends } from './lib/regionMerge';
import {
  NO_FIGURE, REGION_NONE_READABLE, REGION_READ_ABSENT, REGION_READ_ERROR, REGION_READ_LOADING,
  UNIT_NOT_STATED, regionsWithoutRowsText,
  type PanelRead,
} from './lib/regionFormat';
import RowsLeftOutNote from './components/RowsLeftOutNote';
import {
  mwoComplianceByFamily,
  baselineDistribution,
} from './lib/fleetAggregates';
import { allLinksDown, classifyLink } from './lib/linkStatus';

// Top-N HQ size matches per-region size (locked: tightening D). A theater
// commander wants fewer summarized items, not more; configurable later if
// needed.
const HQ_TOP_FACTORS_N = 10;

// The theater-level merges (sumFleetBuckets, mergeTopFactors,
// mergeWearTrends) live in lib/regionMerge.ts, where they test without
// rendering.

// --- panels (inline — HQ-specific rollup displays) -------------------------

export function FleetReadiness({
  fleetSummary, read,
}: {
  fleetSummary: ReturnType<typeof useRegionFleetSummary>['data'];
  read: PanelRead;
}) {
  const sum = useMemo(() => sumFleetBuckets(fleetSummary), [fleetSummary]);
  const empty = fleetSummary.length === 0;
  const t = sum.totals;
  const cell = (n: number | undefined) => (t ? String(n) : NO_FIGURE);
  const noneReadable = !empty && t === null;
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Fleet-Wide Readiness (theater)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="hq-fleet-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="hq-fleet-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="hq-fleet-error">{REGION_READ_ERROR}</div>
      ) : empty ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no region rollup observed yet
        </div>
      ) : noneReadable ? (
        <div className="text-xs text-slate-500" data-testid="hq-fleet-none-readable">{REGION_NONE_READABLE}</div>
      ) : (
        <div className="grid grid-cols-2 gap-3 text-xs">
          <div className="flex justify-between">
            <span className="text-emerald-300">nominal</span>
            <span className="text-slate-200 font-bold">{cell(t?.nominal)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-amber-300">degraded</span>
            <span className="text-slate-200 font-bold">{cell(t?.degraded)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-orange-300">critical</span>
            <span className="text-slate-200 font-bold">{cell(t?.critical)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-red-300">non-operational</span>
            <span className="text-slate-200 font-bold">{cell(t?.non_operational)}</span>
          </div>
          <div className="flex justify-between col-span-2 border-t border-slate-800 pt-1">
            <span className="text-slate-400">total assets</span>
            <span className="text-slate-200 font-bold">{cell(t?.asset_count)}</span>
          </div>
        </div>
      )}
      {!read.isError && sum.regionsWithoutCounts > 0 && (
        <div className="text-[10px] text-amber-400 mt-1" data-testid="hq-fleet-regions-without">
          {regionsWithoutRowsText(sum.regionsWithoutCounts)}
        </div>
      )}
      <RowsLeftOutNote n={read.rowsLeftOut} testId="hq-fleet-rows-left-out" />
    </div>
  );
}

export function TopFactorsTheater({
  topFactors, read,
}: {
  topFactors: ReturnType<typeof useRegionTopFactors>['data'];
  read: PanelRead;
}) {
  const merged = useMemo(
    () => mergeTopFactors(topFactors, HQ_TOP_FACTORS_N),
    [topFactors],
  );
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Top Constraining Factors (theater)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="hq-factors-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="hq-factors-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="hq-factors-error">{REGION_READ_ERROR}</div>
      ) : merged.factors.length === 0 && topFactors.length > 0
        && merged.regionsWithoutFactors === topFactors.length ? (
        <div className="text-xs text-slate-500" data-testid="hq-factors-none-readable">{REGION_NONE_READABLE}</div>
      ) : merged.factors.length === 0 ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no factors observed yet
        </div>
      ) : (
        <div className="space-y-1">
          {merged.factors.map((f) => (
            <div key={f.factor_id} className="flex items-center justify-between text-xs">
              <span className="text-slate-300">{f.factor_id}</span>
              <span className="text-[10px] px-1.5 py-0.5 rounded-sm border border-slate-700 text-slate-300">
                {f.count} asset{f.count === 1 ? '' : 's'}
              </span>
            </div>
          ))}
        </div>
      )}
      {!read.isError && merged.regionsWithoutFactors > 0 && (
        <div className="text-[10px] text-amber-400 mt-1" data-testid="hq-factors-regions-without">
          {regionsWithoutRowsText(merged.regionsWithoutFactors)}
        </div>
      )}
      <RowsLeftOutNote n={read.rowsLeftOut} testId="hq-factors-rows-left-out" />
    </div>
  );
}

function ConfigurationPosture({
  cm, fleet,
}: {
  cm: ReturnType<typeof useAllCmState>['data'];
  fleet: ReturnType<typeof useFleetAssets>['data'];
}) {
  const mwo = useMemo(() => mwoComplianceByFamily(cm, fleet), [cm, fleet]);
  const baselines = useMemo(() => baselineDistribution(cm), [cm]);
  return (
    <div className="panel shrink-0 p-3" data-testid="config-posture">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">Configuration Posture</h2>
      {/* Counts assets with at least one MOD_STATE_OVERDUE mod. It says
          nothing about the rest of the baseline, so it is not labelled as
          conformance. */}
      <div className="text-[10px] text-slate-500 uppercase tracking-wider mb-1">Mods overdue by family</div>
      {mwo.length === 0 && <div className="text-xs text-slate-500 mb-2">—</div>}
      {mwo.map((m) => (
        <div key={m.family} className="flex items-center justify-between text-xs mb-0.5" data-testid={`mods-overdue-${m.family}`}>
          <span className="text-slate-400">{m.family}</span>
          <span className={`font-bold ${m.rate >= 0.9 ? 'text-emerald-400' : m.rate >= 0.5 ? 'text-amber-400' : 'text-rose-400'}`}>
            {m.total - m.compliant}/{m.total}
          </span>
        </div>
      ))}
      <div className="text-[10px] text-slate-500 uppercase tracking-wider mt-2 mb-1">Baseline distribution</div>
      {baselines.length === 0 && <div className="text-xs text-slate-500">—</div>}
      {baselines.map((b) => (
        <div key={b.baseline_id} className="flex justify-between text-xs">
          <span className="text-slate-400 truncate mr-2">{b.baseline_id}</span>
          <span className="text-slate-200 font-bold">{b.count}</span>
        </div>
      ))}
    </div>
  );
}

export function WearTrendsTheater({
  wearTrends, read,
}: {
  wearTrends: ReturnType<typeof useRegionWearTrends>['data'];
  read: PanelRead;
}) {
  const merged = useMemo(() => mergeWearTrends(wearTrends), [wearTrends]);
  return (
    <div className="panel shrink-0 p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">
        Fleet Wear Trends (theater)
      </h2>
      {read.isLoading ? (
        <div className="text-xs text-slate-500" data-testid="hq-wear-loading">{REGION_READ_LOADING}</div>
      ) : read.absent ? (
        <div className="text-xs text-slate-500" data-testid="hq-wear-absent">{REGION_READ_ABSENT}</div>
      ) : read.isError ? (
        <div className="text-xs text-slate-500" data-testid="hq-wear-error">{REGION_READ_ERROR}</div>
      ) : merged.components.length === 0 && wearTrends.length > 0
        && merged.regionsWithoutComponents === wearTrends.length ? (
        <div className="text-xs text-slate-500" data-testid="hq-wear-none-readable">{REGION_NONE_READABLE}</div>
      ) : merged.components.length === 0 ? (
        <div className="text-xs text-slate-500">
          Awaiting first emission — no wear components observed yet
        </div>
      ) : (
        <div className="space-y-1 text-xs font-mono">
          {merged.components.map((c) => (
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
      {!read.isError && merged.regionsWithoutComponents > 0 && (
        <div className="text-[10px] text-amber-400 mt-1" data-testid="hq-wear-regions-without">
          {regionsWithoutRowsText(merged.regionsWithoutComponents)}
        </div>
      )}
      <RowsLeftOutNote n={read.rowsLeftOut} testId="hq-wear-rows-left-out" />
    </div>
  );
}

export default function HqApp() {
  // Pipeline data — ElectricSQL Shapes. cm + fleet used by
  // ConfigurationPosture (MWO compliance by family, baseline distribution)
  // — the per-platform-family slice is NOT in the rolled-up topics.
  //
  // Classified fleet lets us filter out MUNITION-class (in-flight) rows
  // before the family aggregation runs. Configuration Posture is about
  // maintainable HARDWARE (CM discrepancies, MWO/TCTO compliance,
  // baseline assignment); in-flight munitions have none of those
  // concerns and would pollute the family-percent-compliance math.
  const cm = useAllCmState();
  const classifiedFleet = useClassifiedFleet();
  const linkRows = useLinkStatus();
  const linkControl = useLinkControl();
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNowMs(Date.now()), 5000);
    return () => clearInterval(t);
  }, []);

  // Phase 6c.1: theater-level rollup sources.
  // The fleet read is shared with the summary panel, so the route is polled once.
  const regionFleet = useRegionFleetSummary();
  const regionTopFactors = useRegionTopFactors();
  const regionWearTrends = useRegionWearTrends();

  // HQ has no uplink, so it must not freeze on edge_buffer_status.hq_link_severed:
  // at HQ that row belongs to an attached edge's link. HQ is cut off only when
  // every link it monitors reads down; an empty map (nothing observed yet) is
  // not severed, so a cold load never shows the freeze overlay.
  const severed = allLinksDown(
    Array.from(linkRows.links.values(), (row) => classifyLink(row, nowMs)),
  );

  return (
    <div className={`font-mono h-full flex flex-col overflow-hidden transition-colors duration-500 ${severed ? 'freeze-active' : ''}`}>
      <HqHeader linkControl={linkControl} />

      {severed && <HqFreezeOverlay />}

      <main className="flex-1 grid grid-cols-3 grid-rows-[minmax(0,1fr)] gap-4 p-4 overflow-hidden relative z-0 min-h-0">
        <TheaterReadinessPosture />

        {/* Explicit viewport-bounded max-h: the grid-rows + min-h-0 chain
            empirically did not constrain the column to viewport on its
            own (panels overflowed past the fold with no scrollbar). The
            calc bypasses the chain — 140px = Root dev nav bar (h-10 =
            40px) + HqHeader (panel + m-2 + p-3 + border-b-2 + content,
            ~92px) with slop. 100vh inside the calc references the actual
            viewport, NOT the role-view's allocated space, so the nav
            bar must be subtracted here even though MaintainerApp/
            RegionalApp/HqApp themselves don't render it. */}
        <div className="col-span-1 flex flex-col gap-4 overflow-y-auto pr-2 pb-4 min-h-0 max-h-[calc(100vh-140px)]">
          <EdgeAttribution />
          <UnitMovePanels tierKind="hq" />
          <RegionFleetSummary read={regionFleet} />
          <ArrivalsSummary />
          <FleetReadiness fleetSummary={regionFleet.data} read={regionFleet} />
          {/* MunitionsInventory: theater-wide effector rollup by munition
              type. Sibling to FORCE POSTURE (hardware axis) -- this is the
              EFFECTOR axis. The primary source is the effector ledger
              (launch + resupply replayed against the declared load); the
              weapons-capability feed appears as a separate second source
              only when it carries data. See components/hq/MunitionsInventory.tsx
              and lib/munitionsLedger.ts. */}
          <MunitionsInventory />
          <TopFactorsTheater topFactors={regionTopFactors.data} read={regionTopFactors} />
          <ConfigurationPosture
            cm={cm.data}
            fleet={classifiedFleet.data.filter((a) => a.asset_class !== 'MUNITION')}
          />
          <WearTrendsTheater wearTrends={regionWearTrends.data} read={regionWearTrends} />
          <HqDigitalTwin wanActive={!severed} />
          <HqWorkOrders wanActive={!severed} />
          {/* What the egress gate admitted to a destination and why the rest
              was refused, beside the records that destination received.
              Only where the deployment says the hub serves the pane. */}
          {deployment().egressPane && (
            <EgressAdmissionPane defaultDestination={deployment().egressPane!.destination} />
          )}
          {/* ADR-0046 s5: zero, one, or several configured record panes —
              a destination + kind + columns is configuration, not a
              hard-coded component. No config => nothing rendered here. */}
          {deployment().releasedRecordsPanes.map((p) => (
            <ReleasedRecordsPane
              key={`${p.destination}|${p.kind ?? ''}`}
              title={p.title}
              destination={p.destination}
              kind={p.kind}
              columns={p.columns}
              figure={p.figure}
            />
          ))}
        </div>
      </main>
    </div>
  );
}
