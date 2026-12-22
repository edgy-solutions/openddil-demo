// =============================================================================
// TheaterReadinessPosture — theater-tier readiness 3D map
// =============================================================================
// Phase A backend wiring: was DEMO_MOCK with a hardcoded REGIONS array of 4
// fabricated regions and 17 Math.random()-scattered "radar" nodes, all
// DDIL link statuses driven by one global boolean. Now reads:
//
//   * deployment().fobs              — deployment-supplied FOB list. Each
//                                       FOB is rendered as a hub node at
//                                       its real geographic position.
//   * useFleetAssets()               — every asset in the pipeline; counted
//                                       per FOB by edge_id.
//   * useAllLogisticsStatus()        — overall_severity per asset, used to
//                                       break the count down per FOB.
//
// DDIL links: one per FOB, from theater origin (0, 0, 0) to the FOB's
// projected position. Each link's state comes from the link_status row
// whose id is the FOB's edge_id (useLinkStatus + classifyLink). A FOB with
// no row, or a stale one, reads UNKNOWN — never UP.
//
// Phase B owns: visual polish, label placement, clutter management at
// scale, severity-breakdown styling.
// =============================================================================
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Canvas } from '@react-three/fiber';
import { OrbitControls, Grid, Html } from '@react-three/drei';
import * as THREE from 'three';
import { EffectComposer, Bloom } from '@react-three/postprocessing';
import DdilNetworkLink from '../DdilNetworkLink';
import LogisticsHubNode from '../LogisticsHubNode';
import TacticalMapUnderlay from '../TacticalMapUnderlay';
import { TheaterTerrain } from '../terrain/theater';
import { useTheaterTerrain } from '../terrain/theaterData';
import {
  EXAGGERATIONS, loadHqTerrainPrefs, saveHqTerrainPrefs, type Exaggeration, type HqTerrainPrefs,
} from '../terrain/prefs';
import { segBtn, styleLabel } from '../terrain/segBtn';
import { creditLines, resolveTerrainSource } from '../../lib/terrainTiles';
import { deployment, edgeAttachment, type Fob, type EdgeAttachment } from '../../deployment';
import {
  useClassifiedFleet,
  useAllLogisticsStatus,
  useLinkStatus,
  useInFlightMunitionTracks,
  useMunitionTrackFeed,
  useAllEffectorLaunches,
  type ClassifiedFleetAsset,
  type MunitionTrack,
} from '../../hooks';
import { type AssetClass } from '../../lib/assetClass';
import { makeProjection } from '../../lib/geoProjection';
import { buildNodePos, hqLabelText, hqScenePos } from '../../lib/hqPosition';
import { groupByPosition } from '../../lib/coSite';
import { trackLatLon } from '../../lib/munitionTrackLayout';
import MunitionTrackHolo, { CURTAIN_MAX_TRACKS, type Vec3 } from '../MunitionTrackHolo';
import { useMunitionTrails } from '../../hooks/useMunitionTrails';
import EngagementInset, { EngagementInsetFrame, type InsetMarker } from '../EngagementInset';
import { INSET_RECT, clearOfGround, engagementFocus, frameOf, gridStepKm, heightAboveLaunch } from '../../lib/engagementFrame';
import { LinkChips } from '../network/LinkChips';
import { PostureHeader } from '../PostureHeader';
import {
  linkStateWord,
  ddilStatusOfLink,
  type DdilLinkStatus,
  type LinkReading,
  type LinkState,
} from '../../lib/linkStatus';
import { buildTheaterTopology, HQ_NODE, type EdgeState } from '../../lib/theaterTopology';

// Scene scale: HQ canvas spans ~2000 units; ~400 units per deg of lat
// puts a regional-sized bbox (~3°) at ~1200 units across — comfortably
// within view at the default (0, 150, 600) camera.
const HQ_SCENE_SCALE_UNITS_PER_DEG = 400;
/** The engagement inset, lifted clear of the terrain controls under it. */
const HQ_INSET_RECT = { ...INSET_RECT, y: INSET_RECT.y + 36 };
// Markers sit on the terrain (y = 0 with terrain off); tracks rise from their
// launcher's ground by their ellipsoidal height (units per km = units per deg / 111).
const HQ_UNITS_PER_KM = HQ_SCENE_SCALE_UNITS_PER_DEG / 111;
/** Two sites within 0.5 km (in scene units) are drawn as one: one hub, one ring, one label stack. */
const SHARED_EPS = (HQ_SCENE_SCALE_UNITS_PER_DEG / 111.32) * 0.5;
/** Group key of the HQ marker; a symbol cannot clash with a node id. */
const HQ_KEY: unique symbol = Symbol('hq');

// Per-FOB composition breakdown, driven by the asset_class discriminator
// (src/lib/assetClass.ts) rather than by platform_variant pattern-matching.
// The class separates fired-and-in-flight MUNITIONs from LAUNCHERs even
// though both can carry the same platform_variant -- the discriminator
// is "does the asset emit a weapons-capability snapshot."
//
// Categories:
//   * sensors        — asset_class = SENSOR
//   * launchers      — asset_class = LAUNCHER  (real launcher hardware)
//   * facilities     — asset_class = FACILITY
//   * inflight       — in-flight munition_track rows (ADR-0049), not fleet rows;
//                     the MUNITION class only keeps them out of the hardware counts
//   * other          — PLATFORM / UNKNOWN (legacy DIS, unresolved variants)
//
// Reading the COP: a healthy posture has a balanced sensors:launchers
// ratio per FOB. In-flight munitions are shown as a per-FOB ticker (the same
// munition_track rows the map draws as dots) so
// the commander can see engagement activity at a glance without
// polluting the hardware counts.
function categoryOf(cls: AssetClass): 'sensors' | 'launchers' | 'facilities' | 'inflight' | 'other' {
  switch (cls) {
    case 'SENSOR':   return 'sensors';
    case 'LAUNCHER': return 'launchers';
    case 'FACILITY': return 'facilities';
    case 'MUNITION': return 'inflight';
    default:         return 'other';
  }
}

interface FobMetrics {
  fob: Fob;
  /** [x, z] in scene units. */
  scenePos: [number, number];
  total: number;
  byOverallSeverity: Map<string, number>;
  /** Per-category composition counts. Drives the FobLabel composition pill. */
  composition: {
    sensors: number;
    launchers: number;
    facilities: number;
    inflight: number;   // fired munitions currently in flight
    other: number;
  };
  /** This FOB's edge's declared attachment (deployment.json's `edges`,
   *  never inferred here). Drives FobLabel's HQ-ATTACHED tag — see
   *  deployment.ts's `edgeAttachment`. */
  attachment?: EdgeAttachment;
}

/** Edge a track is attributed to: its own edge_id, else its launcher's. */
function trackEdge(t: MunitionTrack, edgeByAsset: Map<string, string | null>): string | null {
  return t.edgeId ?? (t.launcherAssetId ? edgeByAsset.get(t.launcherAssetId) ?? null : null);
}

function buildFobMetrics(
  fobs: Fob[],
  fleet: ClassifiedFleetAsset[],
  logistics: ReturnType<typeof useAllLogisticsStatus>['data'],
  tracks: MunitionTrack[],
  scale: number,
): FobMetrics[] {
  const proj = makeProjection(fobs, scale);
  const sevByAsset = new Map(logistics.map((l) => [l.asset_id, l.overall_severity]));
  const edgeByAsset = new Map(fleet.map((a) => [a.asset_id, a.edge_id]));

  return fobs.map((fob) => {
    const [x, z] = proj.project(fob.lat, fob.lon);
    const assets = fleet.filter((a) => a.edge_id === fob.edge_id);
    const bySev = new Map<string, number>();
    const composition = {
      sensors: 0, launchers: 0, facilities: 0, inflight: 0, other: 0,
    };
    for (const a of assets) {
      const sev = sevByAsset.get(a.asset_id) ?? 'LOGISTICS_SEVERITY_UNSPECIFIED';
      bySev.set(sev, (bySev.get(sev) ?? 0) + 1);
      // MUNITION-class fleet rows no longer feed the in-flight figure.
      const cat = categoryOf(a.asset_class);
      if (cat !== 'inflight') composition[cat]++;
    }
    // A track belongs to the FOB of its own edge_id, else its launcher's.
    composition.inflight = tracks.filter(
      (t) => trackEdge(t, edgeByAsset) === fob.edge_id,
    ).length;
    return {
      fob,
      scenePos: [x, z],
      total: assets.length,
      byOverallSeverity: bySev,
      composition,
      attachment: edgeAttachment(fob.edge_id),
    };
  });
}

/**
 * Posture rollup PER asset_class. Instead of one merged bucket that
 * mixed hardware severity with in-flight munition noise (the 2026-07-08
 * "126 in FORCE POSTURE, 97 in Configuration Posture" divergence),
 * this separates the classes so:
 *   * Hardware readiness (SENSORS + LAUNCHERS + FACILITIES) is the
 *     primary commander question. Munitions in flight don't dilute it.
 *   * IN FLIGHT is a separate ticker showing engagement activity.
 *   * The invariant `ready+degraded+offline+unknown == class_total`
 *     holds within each rollup (symmetric correction, unlike the old
 *     one-way `if totalAssets > accountedFor` clamp).
 *
 * Iteration order: fleet-driven, not logistics-driven. Every asset in
 * `fleet` gets bucketed exactly once by severity via a lookup into
 * logistics; assets with no logistics row default to UNKNOWN. This
 * guarantees totals = fleet.length by construction; there's no way for
 * an orphan logistics row (a stale asset_logistics_status entry whose
 * telemetry_latest_state row has TTL'd out) to inflate the total.
 */
interface PostureRollup {
  ready: number;
  degraded: number;
  offline: number;
  unknown: number;
  total: number;
}

function emptyRollup(): PostureRollup {
  return { ready: 0, degraded: 0, offline: 0, unknown: 0, total: 0 };
}

function bucketSeverity(sev: string | undefined): keyof Omit<PostureRollup, 'total'> {
  switch (sev) {
    case 'LOGISTICS_SEVERITY_OK':
      return 'ready';
    case 'LOGISTICS_SEVERITY_DEGRADED':
      return 'degraded';
    case 'LOGISTICS_SEVERITY_CRITICAL':
    case 'LOGISTICS_SEVERITY_NON_OPERATIONAL':
      return 'offline';
    default:
      return 'unknown';
  }
}

interface ClassRollups {
  sensors:    PostureRollup;
  launchers:  PostureRollup;
  facilities: PostureRollup;
  inflight:   PostureRollup;
  other:      PostureRollup;
}

function buildPostureRollups(
  fleet: ClassifiedFleetAsset[],
  logistics: ReturnType<typeof useAllLogisticsStatus>['data'],
): ClassRollups {
  const sevByAsset = new Map(logistics.map((l) => [l.asset_id, l.overall_severity]));
  const rollups: ClassRollups = {
    sensors:    emptyRollup(),
    launchers:  emptyRollup(),
    facilities: emptyRollup(),
    inflight:   emptyRollup(),
    other:      emptyRollup(),
  };
  for (const a of fleet) {
    const cat = categoryOf(a.asset_class);
    const bucket = bucketSeverity(sevByAsset.get(a.asset_id));
    rollups[cat][bucket]++;
    rollups[cat].total++;
  }
  return rollups;
}

/** EXPORTED FOR TESTS. The FORCE POSTURE grid: a header row then one row
 *  per shown class, each followed by a thin proportional bar.
 *
 *  Column-alignment invariant: every row shares one gridTemplateColumns,
 *  and every severity cell is always rendered (an em dash when zero), so
 *  numbers stay in their column however many severities a row has. The UNK
 *  column exists only when some shown row has unknown assets.
 */
export function PostureGrid({ rollups }: { rollups: ClassRollups }) {
  const rows: Array<{ key: string; label: string; r: PostureRollup }> = [
    { key: 'sensors',   label: 'Sensors',   r: rollups.sensors },
    { key: 'launchers', label: 'Launchers', r: rollups.launchers },
  ];
  if (rollups.facilities.total > 0) rows.push({ key: 'facilities', label: 'Facilities', r: rollups.facilities });
  if (rollups.other.total > 0) rows.push({ key: 'other', label: 'Other', r: rollups.other });
  const showUnk = rows.some((x) => x.r.unknown > 0);
  const cols = ['rdy', 'deg', 'off', ...(showUnk ? (['unk'] as const) : []), 'tot'] as const;
  const colTitle = { rdy: 'RDY', deg: 'DEG', off: 'OFF', unk: 'UNK', tot: 'TOT' } as const;
  const colTone = {
    rdy: 'text-emerald-400', deg: 'text-amber-400', off: 'text-rose-400',
    unk: 'text-slate-400', tot: 'text-slate-400',
  } as const;
  const colValue = (r: PostureRollup, c: (typeof cols)[number]) =>
    ({ rdy: r.ready, deg: r.degraded, off: r.offline, unk: r.unknown, tot: r.total })[c];
  const segs = [
    ['ready', 'bg-emerald-500'], ['degraded', 'bg-amber-500'],
    ['offline', 'bg-rose-500'], ['unknown', 'bg-slate-500'],
  ] as const;
  return (
    <div
      className="grid items-baseline font-mono text-[11px] tabular-nums"
      style={{
        gridTemplateColumns: `1fr repeat(${cols.length}, 2.25rem)`,
        columnGap: '4px',
        rowGap: '2px',
      }}
    >
      <span />
      {cols.map((c) => (
        <span key={c} className="text-[10px] tracking-widest text-slate-500 text-right">{colTitle[c]}</span>
      ))}
      {rows.map(({ key, label, r }) => (
        <React.Fragment key={key}>
          <span data-testid={`posture-row-${key}`} className="text-slate-300 text-left">{label}</span>
          {cols.map((c) => {
            const v = colValue(r, c);
            return c !== 'tot' && v === 0 ? (
              <span key={c} data-col={c} className="text-right text-slate-700">—</span>
            ) : (
              <span key={c} data-col={c} className={`text-right ${colTone[c]}`}>{v}</span>
            );
          })}
          <div
            className="flex h-[3px] rounded-sm overflow-hidden bg-white/5 mt-0.5 mb-2"
            style={{ gridColumn: '1 / -1' }}
          >
            {segs.map(([k, bg]) => r[k] > 0 && (
              <div key={k} className={bg} style={{ flexGrow: r[k], flexBasis: 0 }} />
            ))}
          </div>
        </React.Fragment>
      ))}
    </div>
  );
}

function AbstractContinents() {
  // Flat decorative ground plane. An earlier displacement pass here never ran:
  // it read the geometry ref inside useMemo, before the ref attached, so the
  // plane has always rendered flat; it would also have moved vertices within
  // the plane (PlaneGeometry has z = 0) rather than raising terrain.
  return (
    <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, -5, 0]}>
      <planeGeometry args={[2000, 2000, 60, 60]} />
      <meshStandardMaterial color={0x020617} metalness={0.6} roughness={0.4} flatShading={true} />
    </mesh>
  );
}

/** EXPORTED FOR TESTS. The label it renders is the only per-FOB UI this
 *  component produces, and it is mounted through drei's <Html> inside an
 *  R3F <Canvas> — reachable only once the Canvas's scene graph is mounted
 *  (a layout effect gated on a real DOM measurement), not through a plain
 *  render. Exporting this inner piece lets it be render-tested directly,
 *  same reasoning as deployment.ts's parseTier/parseEgressPane: a render
 *  decision gets a direct test rather than one that can't observe it. */
const LINK_WORD_CLASS: Record<LinkState, string> = {
  up: 'text-emerald-400',
  idle: 'text-amber-400',
  down: 'text-rose-400',
  unknown: 'text-slate-400',
};

const DDIL_STATUS: Record<EdgeState, DdilLinkStatus> = {
  up: ddilStatusOfLink('up'),
  idle: ddilStatusOfLink('idle'),
  down: ddilStatusOfLink('down'),
  unknown: ddilStatusOfLink('unknown'),
  unreachable: 'UNREACHABLE',
};

export function FobLabel({
  position, label, total, composition, attachment, link, unreachableVia, linkTo, above,
}: {
  position: [number, number, number];
  label: string;
  total: number;
  composition: {
    sensors: number; launchers: number; facilities: number;
    inflight: number; other: number;
  };
  /** This FOB's edge's declared attachment. 'hq' renders the HQ-ATTACHED
   *  tag; 'tier' and undeclared (undefined) render the label unchanged. */
  attachment?: EdgeAttachment;
  /** This FOB's link reading. Absent renders as UNKNOWN, never UP. */
  link?: LinkReading;
  /** Set when an ancestor link is down: the link then reads UNREACHABLE
   *  through that ancestor, whatever its own row says. */
  unreachableVia?: string;
  /** Set when this FOB sits at its parent's site, so its link is not drawn:
   *  names the parent after the word ("HQ" or a tier id). */
  linkTo?: string;
  /** Chips stacked above the badge (HQ and region labels sharing this FOB's
   *  site). The badge itself keeps its position; they grow upward. */
  above?: React.ReactNode;
}) {
  const reading: LinkReading = link ?? { state: 'unknown', declaredIdle: false };
  const word = unreachableVia ? `UNREACHABLE via ${unreachableVia}` : linkStateWord(reading);
  const wordClass = unreachableVia ? 'text-slate-400' : LINK_WORD_CLASS[reading.state];
  // Composition pill: sensors + LAUNCHER hardware + facilities. In-flight
  // munitions surface as a smaller separate ticker (IN FLIGHT: N) so
  // they don't distort the hardware picture -- a FOB with 4 launchers
  // that just fired 20 interceptors is still "4 launchers," not "24."
  // Legacy DIS / unresolved variants fall through to `other`.
  const hasOrbatComposition =
      composition.sensors > 0 || composition.launchers > 0 || composition.facilities > 0;
  const badge = (
    <div className="font-mono text-[10px] tracking-widest text-cyan-200 bg-slate-900/80 border border-slate-700 px-2 py-1 rounded-sm">
      <div className="text-slate-200 font-bold">
        {label}
        {attachment === 'hq' && (
          <span
            className="ml-2 text-[9px] tracking-widest px-1.5 py-0.5 border border-cyan-700/50 bg-cyan-900/30 text-cyan-300 uppercase rounded-sm cursor-help"
            title="Writes straight to HQ. No edge store: this is not edge data that survives a WAN cut."
          >
            HQ-ATTACHED
          </span>
        )}
        <span
          className={`ml-2 text-[9px] tracking-widest ${wordClass}`}
          data-link-state={word}
        >
          {word}
        </span>
        {linkTo && (
          <span className="ml-1 text-[9px] tracking-widest text-slate-400" data-link-to={linkTo}>→ {linkTo}</span>
        )}
      </div>
      {hasOrbatComposition ? (
        <div className="flex gap-2 text-[9px] mt-0.5">
          {composition.sensors > 0 && (
            <span className="text-cyan-300">{composition.sensors} SENS</span>
          )}
          {composition.launchers > 0 && (
            <span className="text-amber-300">{composition.launchers} LNCH</span>
          )}
          {composition.facilities > 0 && (
            <span className="text-slate-400">{composition.facilities} FAC</span>
          )}
          {composition.other > 0 && (
            <span className="text-slate-500">{composition.other} OTHER</span>
          )}
          {composition.inflight > 0 && (
            <span className="text-amber-500 border-l border-slate-700 pl-2">
              {composition.inflight} FLT
            </span>
          )}
        </div>
      ) : (
        <div className="text-[9px] text-slate-400">
          {total} ASSET{total === 1 ? '' : 'S'}
        </div>
      )}
    </div>
  );
  return (
    <Html
      position={position}
      center
      style={{
        // Small floating badge above the FOB marker — pointerEvents none so
        // OrbitControls still receives drags through it.
        pointerEvents: 'none',
        transform: 'translateY(-32px)',
        whiteSpace: 'nowrap',
      }}
    >
      {above ? (
        <div className="relative">
          {badge}
          <div className="absolute bottom-full left-1/2 -translate-x-1/2 mb-1">{above}</div>
        </div>
      ) : badge}
    </Html>
  );
}

export default function TheaterReadinessPosture() {
  const dep = deployment();
  const { fobs, tiers, hq, tierSites } = dep;
  const linkRows = useLinkStatus();
  // Re-evaluated on a timer so a monitor that stops writing ages out to
  // UNKNOWN without waiting for another row to arrive.
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNowMs(Date.now()), 5000);
    return () => clearInterval(t);
  }, []);
  const fleet = useClassifiedFleet();
  const logistics = useAllLogisticsStatus();
  const tracks = useInFlightMunitionTracks();
  // Trails read the feed, which also carries recently ended rows; counts stay on `tracks`.
  const trackFeed = useMunitionTrackFeed();
  const launches = useAllEffectorLaunches();

  // Projection is computed once here and shared with both the FOB metrics
  // (for marker positions) and the TacticalMapUnderlay (so a deployment-
  // configured map image lines up with the FOBs geographically).
  const proj = useMemo(
    () => makeProjection(fobs, HQ_SCENE_SCALE_UNITS_PER_DEG),
    [fobs],
  );

  // Terrain: the controls' state, the tile source, and the box around the FOBs
  // (and the HQ, if it is configured). With no FOBs there is nothing to frame.
  const [tp, setTp] = useState<HqTerrainPrefs>(loadHqTerrainPrefs);
  const updateTp = useCallback((patch: Partial<HqTerrainPrefs>) => {
    setTp((prev) => {
      const next = { ...prev, ...patch };
      saveHqTerrainPrefs(next);
      return next;
    });
  }, []);
  const terrainSource = useMemo(() => resolveTerrainSource(dep.terrain), [dep.terrain]);
  const terrainPoints = useMemo(() => (hq ? [...fobs, hq] : fobs), [fobs, hq]);
  const terrainAvailable = fobs.length > 0;
  const terrainOn = terrainAvailable && tp.on;
  const terrain = useTheaterTerrain({
    points: terrainPoints, projection: proj, source: terrainSource, style: tp.style, exag: tp.exag, on: terrainOn,
  });
  const { groundY } = terrain;
  // A failed theater load falls back to the terrain-off scene; the credit says so.
  const terrainShown = terrainOn && !terrain.failed;
  const credits = terrain.failed ? ['Terrain data unavailable'] : creditLines(terrainSource, {
    style: tp.style,
    landMask: terrain.mask.theater !== null || terrain.mask.surround !== null,
    water: !!terrain.water,
  });

  const metrics = useMemo(
    () => buildFobMetrics(fobs, fleet.data, logistics.data, tracks.data, HQ_SCENE_SCALE_UNITS_PER_DEG),
    [fobs, fleet.data, logistics.data, tracks.data],
  );

  // Per-class posture rollups: hardware (SENSORS / LAUNCHERS / FACILITIES)
  // gets a severity breakdown; the IN FLIGHT count is the in-flight
  // munition_track rows (ADR-0049), not MUNITION-class fleet rows.
  // The severity/class split solves two divergences we saw earlier:
  //   1. FORCE POSTURE (asset_logistics_status count) diverging from
  //      the GLOBAL FLEET header (telemetry_latest_state count). Fleet-
  //      driven iteration guarantees per-class total = per-class fleet.
  //   2. LAUNCHER hardware readiness being polluted by fired-and-in-flight
  //      munition rows using the same platform_variant.
  const rollups = useMemo(
    () => buildPostureRollups(fleet.data, logistics.data),
    [fleet.data, logistics.data],
  );

  // The drawn topology: the chart's tier tree when deployment.json carries
  // one, else one link per FOB straight to HQ. Counts run over the drawn
  // edges, each read from its own link_status row.
  const topo = useMemo(
    () => buildTheaterTopology(tiers, fobs, linkRows.links, nowMs, tierSites),
    [tiers, fobs, linkRows.links, nowMs, tierSites],
  );
  const totalLinks = topo.edges.length;
  // Null until the link_status shape has synced: not yet known, not zero.
  const linkCounts = linkRows.isLoading && !linkRows.isError ? null : topo.counts;
  // The panel goes red only when nothing is reachable, not on one bad link.
  const severed = totalLinks > 0 && topo.edges.every((e) => e.state === 'down' || e.state === 'unreachable');
  // Scene [x, z] per drawn node; HQ is at its configured location, else the origin.
  const hqPos = useMemo(() => hqScenePos(hq, proj), [hq, proj]);
  const nodePos = useMemo(
    () => buildNodePos(topo.nodes, proj, hqPos),
    [topo.nodes, proj, hqPos],
  );
  const drawnMetrics = useMemo(
    () => metrics.filter((m) => topo.nodes.some((n) => n.fob === m.fob)),
    [metrics, topo.nodes],
  );
  const edgeById = useMemo(() => new Map(topo.edges.map((e) => [e.id, e])), [topo.edges]);
  // Sites within SHARED_EPS draw as one. Input order puts a FOB's node first so the
  // group sits at the FOB, then HQ, then the nodes with no FOB.
  const siteGroups = useMemo(() => groupByPosition<string | typeof HQ_KEY>([
    ...topo.nodes.filter((n) => n.fob).map((n) => ({ key: n.id, pos: nodePos.get(n.id)! })),
    { key: HQ_KEY, pos: hqPos },
    ...topo.nodes.filter((n) => !n.fob).map((n) => ({ key: n.id, pos: nodePos.get(n.id)! })),
  ], SHARED_EPS), [topo.nodes, nodePos, hqPos]);
  const groupOf = useMemo(() => {
    const m = new Map<string | typeof HQ_KEY, number>();
    siteGroups.forEach((g, i) => g.keys.forEach((k) => m.set(k, i)));
    return m;
  }, [siteGroups]);
  // A tier at its parent's site has a zero-length link: not drawn, and its
  // label names the parent instead.
  const coSitedWithParent = useCallback(
    (id: string, to: string) => groupOf.get(id) === groupOf.get(to === HQ_NODE ? HQ_KEY : to),
    [groupOf],
  );

  // The launcher's own fleet position, projected to the ground, when it has
  // one; otherwise its FOB (this map draws FOBs, not individual assets).
  const launcherOf = useCallback((t: MunitionTrack): Vec3 | undefined => {
    const own = t.launcherAssetId ? fleet.data.find((a) => a.asset_id === t.launcherAssetId)?.position : null;
    if (own) {
      const [x, z] = proj.project(own.lat, own.lon);
      return [x, groundY(x, z), z];
    }
    const edgeByAsset = new Map(fleet.data.map((a) => [a.asset_id, a.edge_id]));
    const lEdge = t.launcherAssetId ? edgeByAsset.get(t.launcherAssetId) : null;
    const fob = lEdge ? drawnMetrics.find((m) => m.fob.edge_id === lEdge) : undefined;
    return fob ? [fob.scenePos[0], groundY(fob.scenePos[0], fob.scenePos[1]), fob.scenePos[1]] : undefined;
  }, [fleet.data, drawnMetrics, proj, groundY]);
  // Flight height is true-scale above the launcher's own ground (FOB altitude
  // is not flight). Terrain relief is exaggerated by `exag`, so the clamp keeps
  // a low track out of the hills.
  const projectTrack = useCallback((t: MunitionTrack): Vec3 | null => {
    const ll = trackLatLon(t);
    if (!ll) return null;
    const [x, z] = proj.project(ll.lat, ll.lon);
    const launchAlt = t.launcherAssetId ? fleet.data.find((a) => a.asset_id === t.launcherAssetId)?.position?.alt : undefined;
    const base = launcherOf(t)?.[1] ?? groundY(x, z);
    return [x, clearOfGround(base + heightAboveLaunch(ll.h, launchAlt, HQ_UNITS_PER_KM), groundY(x, z), HQ_UNITS_PER_KM), z];
  }, [proj, fleet.data, launcherOf, groundY]);
  const trails = useMunitionTrails(trackFeed.data, projectTrack, launcherOf);
  const trackById = useMemo(() => new Map(trackFeed.data.map((t) => [t.munitionAssetId, t])), [trackFeed.data]);
  // Target: the Fire PDU's target (effector_launch, by event_urn), at that asset's fleet position.
  const targetOf = useMemo(() => {
    const targetByUrn = new Map<string, string>();
    for (const l of launches.data) if (l.eventUrn && l.targetAssetId) targetByUrn.set(l.eventUrn, l.targetAssetId);
    const posById = new Map(fleet.data.map((a) => [a.asset_id, a.position]));
    return (t: MunitionTrack | undefined): Vec3 | undefined => {
      const id = t?.eventUrn ? targetByUrn.get(t.eventUrn) : undefined;
      const pos = id ? posById.get(id) : null;
      if (!pos) return undefined;
      const [x, z] = proj.project(pos.lat, pos.lon);
      return [x, groundY(x, z), z];
    };
  }, [launches.data, fleet.data, proj, groundY]);

  // Engagement inset: the same scene framed on what is in flight, nodes as dots.
  const insetFocus = useMemo(
    () => engagementFocus(trails.map((m) => ({ trail: m.trail, launcher: m.launcher, target: targetOf(trackById.get(m.id)) }))),
    [trails, targetOf, trackById],
  );
  const insetMarkers = useMemo<InsetMarker[]>(() => [
    ...topo.nodes.flatMap((n) => {
      const p = nodePos.get(n.id);
      return p ? [{ at: [p[0], groundY(p[0], p[1]), p[1]] as Vec3, color: '#22d3ee' }] : [];
    }),
    { at: [hqPos[0], groundY(hqPos[0], hqPos[1]), hqPos[1]] as Vec3, color: '#10b981' },
  ], [topo.nodes, nodePos, hqPos, groundY]);
  // The inset's ground is the first launcher's, as in regional.
  const insetGround = trails.find((m) => m.launcher)?.launcher?.[1] ?? 0;
  const insetFrame = frameOf(insetFocus, insetGround);
  const inflightCount = trails.filter((m) => !m.ending).length;
  const insetLabel = `ENGAGEMENT · ${inflightCount} IN FLIGHT${
    insetFrame ? ` · GRID ${gridStepKm(insetFrame.r, HQ_UNITS_PER_KM)} KM` : ''}`;

  return (
    <div className={`col-span-2 panel flex flex-col relative overflow-hidden transition-all duration-500 ${severed ? 'border-rose-900 shadow-[inset_0_0_30px_rgba(225,29,72,0.2)]' : ''}`} id="panel-theater-readiness">
      <div className="absolute top-4 left-4 z-10 pointer-events-none w-full pr-8 flex justify-between items-start gap-4">
        <PostureHeader
          eyebrow="HQ · THEATER"
          title="THEATER READINESS POSTURE"
          severed={severed}
          meta={<>
            {/* "0 FOBS // 14 ASSETS" invited the reading that fourteen
                assets had lost their sites. FOBs are deployment-supplied
                map topology; assets are live data. An empty FOB list is a
                deployment that did not configure a map, and saying so is
                shorter than the confusion it prevents. */}
            {fobs.length > 0 ? `${fobs.length} FOB${fobs.length === 1 ? '' : 'S'}` : 'no FOB topology'}
            <span className="ml-3 opacity-60">{fleet.data.length} ASSET{fleet.data.length === 1 ? '' : 'S'}</span>
            {inflightCount > 0 && (
              <span className="ml-3 text-amber-400">· {inflightCount} IN FLIGHT</span>
            )}
          </>}
        />
        {/* The right-hand panels' look (.panel: zinc-800 border, rounded-xl, zinc-900/40 fill), spelled as
            utilities: .panel is unlayered CSS, so it would beat any bg/border utility here. The fill is
            .panel's zinc-900/40 over the page's slate-950, made opaque so the map behind the card
            (a darker blue than the page) does not tint it away from the right column. */}
        <div
          data-testid="hq-posture-hud"
          className={`w-72 rounded-xl border bg-slate-950 bg-[linear-gradient(rgb(24_24_27/0.4),rgb(24_24_27/0.4))] shadow-lg px-4 py-3 text-left ${severed ? 'border-rose-900' : 'border-zinc-800'}`}
        >
          {/* GLOBAL LINK STATUS — transport-level, counted per FOB from link_status
              ⚠ THE LINK COUNT IS THE FOB COUNT. `totalLinks = metrics.length`,
              and metrics come from `deployment().fobs`. A deployment that
              supplies no FOB topology therefore has ZERO links, and the
              panel used to render that as a confident "0 UP" — which reads
              as "both links are down" beside eight assets streaming at 1s.
              It was an absent CONFIGURATION rendered as a claim about
              TRANSPORT: the two are unrelated, and only one of them was
              being measured. Same root as the "0 FOBS" readout beside a
              live fleet. */}
          <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">GLOBAL LINK STATUS</h2>
          <span
            hidden
            data-testid="hq-topology"
            data-edge-count={topo.edges.length}
            data-node-ids={topo.nodes.map((n) => n.id).join(',')}
            data-hq-pos={`${hqPos[0]},${hqPos[1]}`}
            data-hq-label={hqLabelText(hq)}
          />
          {totalLinks === 0 ? (
            <div className="text-xs font-rajdhani text-slate-500 text-left leading-tight"
                 title="Links are counted per FOB, from deployment().fobs. This deployment supplies no FOB topology, so there is nothing to report the status OF — which is not the same as reporting that the links are down.">
              no FOB topology configured
            </div>
          ) : (
            <LinkChips counts={linkCounts} />
          )}
          <div className="mt-3 pt-3 border-t border-slate-800">
            {/* FORCE POSTURE — split by asset_class so the commander sees
                hardware readiness cleanly instead of one merged bucket
                polluted by in-flight munition telemetry rows. Only the
                non-empty classes render, so a facility-less deployment
                reads as SENSORS+LAUNCHERS rather than SENSORS+LAUNCHERS+
                (0 FACILITIES). IN FLIGHT is a separate ticker -- it's
                an activity signal, not a readiness one.

                Full munitions inventory (per-type available/expended/
                failed rollup) lands in the sibling MUNITIONS panel in
                Phase 3, once we've confirmed the initial-ammo derivation
                rule against a fresh scenario. Until then, IN FLIGHT is
                the placeholder that at least tells the commander an
                engagement is under way. */}
            <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2">FORCE POSTURE</h2>
            <PostureGrid rollups={rollups} />
            {tracks.data.length > 0 && (
              <div className="flex items-center justify-between font-mono text-[11px] tracking-wider pt-2 mt-1 border-t border-slate-800">
                <span className="text-slate-500">IN FLIGHT</span>
                <span className="text-amber-300 font-bold">{tracks.data.length}</span>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Placed like regional: the engagement inset is bottom-left with the terrain controls under it;
          bottom-right is the link legend (lifted above the credit when terrain is on) and the credit. */}
      <div className={`absolute ${terrainOn ? 'bottom-10' : 'bottom-4'} right-4 z-10`}>
        <div className="bg-slate-900/80 border border-slate-700 p-3 text-[10px] font-mono">
          <div className="flex items-center gap-2 mb-2"><div className="w-3 h-3 bg-emerald-500"></div><span className="text-slate-300">NOMINAL LINK</span></div>
          <div className="flex items-center gap-2 mb-2"><div className="w-3 h-3 bg-amber-500"></div><span className="text-slate-300">IDLE LINK</span></div>
          <div className="flex items-center gap-2 mb-2"><div className="w-3 h-3 bg-rose-500"></div><span className="text-slate-300">SEVERED LINK</span></div>
          <div className="flex items-center gap-2 mb-2"><div className="w-3 h-3 bg-slate-500"></div><span className="text-slate-300">UNKNOWN LINK</span></div>
          <div className="flex items-center gap-2"><div className="w-3 h-3 border border-dashed border-slate-400"></div><span className="text-slate-300">UNREACHABLE (ANCESTOR DOWN)</span></div>
        </div>
      </div>
      {terrainAvailable && (
        <div
          data-testid="hq-terrain-controls"
          className="absolute bottom-10 left-4 z-10 pointer-events-auto font-mono text-[10px] uppercase tracking-wider"
        >
          <div
            className="flex flex-wrap items-center gap-3 border border-slate-700 bg-slate-900/80 px-2 py-1 font-mono text-[10px] uppercase tracking-wider"
          >
            <button
              type="button"
              data-testid="hq-terrain-toggle"
              aria-pressed={tp.on}
              onClick={() => updateTp({ on: !tp.on })}
              className={segBtn(tp.on)}
            >
              TERRAIN {tp.on ? 'ON' : 'OFF'}
            </button>
            {tp.on && (
              <>
                <div role="group" aria-label="Terrain style" className="flex">
                  <button
                    type="button"
                    data-testid="hq-terrain-style-holo"
                    aria-pressed={tp.style === 'holo'}
                    onClick={() => updateTp({ style: 'holo' })}
                    className={segBtn(tp.style === 'holo')}
                  >
                    HOLO
                  </button>
                  <button
                    type="button"
                    data-testid="hq-terrain-style-sat"
                    aria-pressed={tp.style === 'sat'}
                    onClick={() => updateTp({ style: 'sat' })}
                    className={segBtn(tp.style === 'sat')}
                  >
                    {styleLabel(terrainSource.basemap)}
                  </button>
                </div>
                <div role="group" aria-label="Relief exaggeration" className="flex items-center gap-1">
                  <span className="text-slate-500">RELIEF</span>
                  {EXAGGERATIONS.map((x: Exaggeration) => (
                    <button
                      key={x}
                      type="button"
                      data-testid={`hq-terrain-exag-${x}`}
                      aria-pressed={tp.exag === x}
                      onClick={() => updateTp({ exag: x })}
                      className={segBtn(tp.exag === x)}
                    >
                      ×{x}
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
      )}
      {terrainOn && (
        <div
          data-testid="hq-terrain-attribution"
          className="absolute bottom-1 right-4 z-10 max-w-[60%] text-right text-[9px] font-mono text-slate-500 pointer-events-none"
        >
          {credits.map((l) => <div key={l}>{l}</div>)}
        </div>
      )}

      <div className="absolute inset-0 cursor-move">
        {/* Camera far plane lifted from default 2000 → 8000. AbstractContinents
            is a 2000×2000 plane at Y=-5 with material color 0x020617 (same as
            background + fog far color). At max zoom (OrbitControls maxDistance
            1200) on a 45° angle, the far edge of AbstractContinents lands at
            ~2030 units from camera — past the default far plane. It gets
            clipped, blends into the background, and reads as "horizon dropping
            into solid color and blanking the screen" on zoom-out. 8000 leaves
            comfortable headroom for any camera position the OrbitControls
            permits + the full scene extent. */}
        {/* isolation: drei <Html> labels carry z-indexes up to ~16.7M, which beat the z-10
            HUD overlays. A stacking context on the Canvas keeps them all beneath. */}
        <Canvas style={{ isolation: 'isolate' }} camera={{ position: [0, 150, 600], fov: 45, near: 0.1, far: 8000 }}>
          <color attach="background" args={[0x020617]} />
          {/* Linear fog: starts at 200 (close-range depth cue stays the
              same as before) and reaches full opacity at 4000. Earlier
              the far value was 1500, which is below the OrbitControls
              maxDistance of 1200 + the scene's lateral extent (~600
              units across) — so at max zoom-out, far points of the
              ground plane were at ~1400-1500 distance from camera and
              hit the fog wall, blanking the view as "horizon dropping
              into the haze." 4000 keeps depth cueing for the FOB region
              while leaving headroom for the user to zoom out and still
              see the scene. */}
          <fog attach="fog" args={[0x020617, 200, 4000]} />
          <ambientLight intensity={0.8} />
          <directionalLight position={[200, 500, 200]} intensity={1.5} color={0x22d3ee} />
          <hemisphereLight groundColor={0x020617} intensity={0.5} />

          <OrbitControls enableDamping dampingFactor={0.05} maxDistance={1200} minDistance={200} maxPolarAngle={Math.PI / 2 - 0.1} target={[0, 0, 0]} />

          {/* Flat-ground decoration gives way to the terrain. */}
          {!terrainShown && (<>
            <Grid
              position={[0, -2, 0]}
              args={[2000, 2000]}
              cellSize={20}
              cellThickness={0.5}
              sectionSize={100}
              sectionThickness={1.5}
              cellColor="#22d3ee"
              sectionColor="#10b981"
              /* drei's Grid fadeDistance is the camera-distance over which
               * the grid lines fade to transparent (default 100). Earlier
               * fadeDistance=1500 meant the grid was nearly invisible when
               * the user zoomed out to OrbitControls maxDistance=1200 — the
               * fade factor at that distance was (1500-1200)/1500 = 0.2,
               * leaving only 20% of the grid intensity. Combined with the
               * AbstractContinents clipping past the camera far plane,
               * this read as "scene blanks on zoom-out." 5000 keeps the
               * grid visible at any camera position the OrbitControls
               * permits. */
              fadeDistance={5000}
            />

            {/* Concentric rings — visual scale reference, unchanged. */}
            <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, -1.9, 0]}>
              <ringGeometry args={[200, 202, 64]} />
              <meshBasicMaterial color={0x22d3ee} transparent opacity={0.15} side={THREE.DoubleSide} />
            </mesh>
            <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, -1.9, 0]}>
              <ringGeometry args={[400, 404, 64]} />
              <meshBasicMaterial color={0x10b981} transparent opacity={0.1} side={THREE.DoubleSide} />
            </mesh>
            <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, -1.9, 0]}>
              <ringGeometry args={[600, 606, 64]} />
              <meshBasicMaterial color={0x22d3ee} transparent opacity={0.05} side={THREE.DoubleSide} />
            </mesh>

            <AbstractContinents />
          </>)}

          {/* One hub and ring per site: tiers and HQ sharing a spot draw once. A hub for
              any HQ or non-derived tier; a ring for HQ or any tier that rolls up children
              (a derived region without children draws nothing). */}
          {siteGroups.map((g, gi) => {
            const [x, z] = g.pos;
            const nodes = g.keys.flatMap((k) => (k === HQ_KEY ? [] : [topo.nodes.find((n) => n.id === k)!]));
            const hasHq = g.keys.includes(HQ_KEY);
            const hub = hasHq || nodes.some((n) => !n.derived);
            const ring = hasHq || nodes.some((n) => n.hasChildren);
            if (!hub && !ring) return null;
            return (
              <group key={`site-${gi}`} userData={{ insetHidden: true }}>
                {hub && <LogisticsHubNode position={[x, groundY(x, z), z]} />}
                {ring && (
                  <mesh position={[x, groundY(x, z) + 0.5, z]} rotation={[-Math.PI / 2, 0, 0]}>
                    <ringGeometry args={[7, 8.5, 32]} />
                    <meshBasicMaterial color={0x22d3ee} transparent opacity={0.8} side={THREE.DoubleSide} />
                  </mesh>
                )}
              </group>
            );
          })}

          {/* DDIL links: each drawn tier to its parent's node (HQ = its marker). */}
          {topo.edges.map((e) => {
            const [sx, sz] = nodePos.get(e.id)!;
            const [ex, ez] = nodePos.get(e.to) ?? hqPos;
            if (coSitedWithParent(e.id, e.to)) return null; // same site: zero length
            return (
              <DdilNetworkLink
                key={`link-${e.id}`}
                start={new THREE.Vector3(sx, groundY(sx, sz), sz)}
                end={new THREE.Vector3(ex, groundY(ex, ez), ez)}
                status={DDIL_STATUS[e.state]}
                via={e.via}
                groundY={groundY}
              />
            );
          })}

          {/* One label stack per site, top to bottom: HQ, each tier without a FOB, then the
              FOB's own label + composition breakdown. The FOB badge keeps its screen
              position (the chips grow upward from it). A site with no FOB anchors its
              bottom chip where a lone chip sits. */}
          {siteGroups.map((g, gi) => {
            const nodes = g.keys.flatMap((k) => (k === HQ_KEY ? [] : [topo.nodes.find((n) => n.id === k)!]));
            const chips: React.ReactNode[] = [];
            if (g.keys.includes(HQ_KEY)) {
              chips.push(
                <div key="hq" data-testid="hq-node-label"
                     className="font-mono text-[10px] tracking-widest text-cyan-200 bg-slate-900/80 border border-slate-700 px-2 py-1 rounded-sm">
                  <span className="text-slate-200 font-bold">{hqLabelText(hq)}</span>
                </div>,
              );
            }
            for (const n of nodes.filter((nn) => !nn.fob)) {
              const e = edgeById.get(n.id);
              const word = e ? (e.via ? `UNREACHABLE via ${e.via}` : linkStateWord(e.reading)) : '';
              const linkTo = e && !e.via && coSitedWithParent(e.id, e.to)
                ? (e.to === HQ_NODE ? 'HQ' : e.to) : undefined;
              chips.push(
                <div key={`region-${n.id}`} className="font-mono text-[10px] tracking-widest text-cyan-200 bg-slate-900/80 border border-slate-700 px-2 py-1 rounded-sm">
                  <span className="text-slate-200 font-bold">{n.id}</span>
                  {e && <span className="ml-2 text-[9px]" data-link-state={word}>{word}</span>}
                  {linkTo && <span className="ml-1 text-[9px] tracking-widest text-slate-400" data-link-to={linkTo}>→ {linkTo}</span>}
                </div>,
              );
            }
            const fobMetrics = nodes.filter((nn) => nn.fob).map((nn) => drawnMetrics.find((m) => m.fob === nn.fob)).filter((m) => !!m);
            if (fobMetrics.length === 0) {
              if (chips.length === 0) return null;
              const [x, z] = g.pos;
              const bottom = chips[chips.length - 1];
              const rest = chips.slice(0, -1);
              return (
                <Html key={`site-label-${gi}`} position={[x, groundY(x, z), z]} center
                      style={{ pointerEvents: 'none', transform: 'translateY(-24px)', whiteSpace: 'nowrap' }}>
                  <div className="relative">
                    {bottom}
                    {rest.length > 0 && (
                      <div className="absolute bottom-full left-1/2 -translate-x-1/2 mb-1 flex flex-col items-center gap-1">{rest}</div>
                    )}
                  </div>
                </Html>
              );
            }
            return fobMetrics.map((m, mi) => (
              <FobLabel
                key={`label-${m.fob.edge_id}`}
                position={[m.scenePos[0], groundY(m.scenePos[0], m.scenePos[1]), m.scenePos[1]]}
                label={m.fob.label || m.fob.edge_id}
                total={m.total}
                composition={m.composition}
                attachment={m.attachment}
                link={edgeById.get(m.fob.edge_id)?.reading}
                unreachableVia={edgeById.get(m.fob.edge_id)?.via}
                linkTo={(() => {
                  const fe = edgeById.get(m.fob.edge_id);
                  return fe && !fe.via && coSitedWithParent(fe.id, fe.to)
                    ? (fe.to === HQ_NODE ? 'HQ' : fe.to) : undefined;
                })()}
                above={mi === 0 && chips.length > 0
                  ? <div className="flex flex-col items-center gap-1">{chips}</div>
                  : undefined}
              />
            ));
          })}

          {/* In-flight munition tracks (ADR-0049): a holographic track drawn in
              screen pixels, with a ring on the launcher's FOB when the launcher
              is attributed to one. */}
          {trails.map((m) => (
            <MunitionTrackHolo
              key={`track-${m.id}`}
              track={trackById.get(m.id) ?? { munitionAssetId: m.id, launcherAssetId: null }}
              trail={m.trail}
              groundY={m.launcher?.[1] ?? insetGround}
              launcher={m.launcher}
              target={targetOf(trackById.get(m.id))}
              ending={m.ending}
              curtain={trails.length <= CURTAIN_MAX_TRACKS}
            />
          ))}

          <React.Suspense fallback={null}>
            {terrainShown
              ? <TheaterTerrain data={terrain} style={tp.style} exag={tp.exag} />
              : <TacticalMapUnderlay projection={proj} />}
          </React.Suspense>

          <EffectComposer>
            <Bloom luminanceThreshold={0.2} mipmapBlur intensity={1.2} luminanceSmoothing={0.9} />
          </EffectComposer>
          {/* After the composer (priority 2): the inset draws without bloom. */}
          <EngagementInset focus={insetFocus} markers={insetMarkers} groundY={insetGround} unitsPerKm={HQ_UNITS_PER_KM} rect={terrainAvailable ? HQ_INSET_RECT : INSET_RECT} />
        </Canvas>
        <EngagementInsetFrame visible={insetFocus.length > 0} label={insetLabel} rect={terrainAvailable ? HQ_INSET_RECT : INSET_RECT} />
      </div>

      {severed && <div className="absolute inset-0 bg-rose-950/30 z-20 pointer-events-none"></div>}

      <div className="absolute bottom-4 left-4 z-10 text-[10px] font-mono text-slate-500 uppercase tracking-tighter pointer-events-none">
        [LMB] PAN CONTINENT • [RMB] ROTATE • [SCROLL] ZOOM
      </div>
    </div>
  );
}
