// =============================================================================
// AlertFeed — recent tactical events (CloudEvents)
// =============================================================================
// Phase 4b rewrite. Was fed by a polled /api/alerts endpoint that never
// existed plus locally-synthesised {id,msg,type,time} alerts. Now renders
// real CloudEvents from the tactical_events shape (useTacticalEvents):
// type, subject, severity, time.
//
// 2026-06-30: maintainer-attention flow. The maintainer view stares at
// ONE asset at a time, so a CRITICAL transition on a DIFFERENT asset
// would previously land in the events shape but the operator would
// never see it (the feed was filtered to selectedAssetId only). Now
// the feed renders fleet-wide events; rows for OTHER assets get a
// chevron + slightly different background to call out the "look
// elsewhere" affordance; clicking any row switches the active asset
// to that event's subject so the 3D drill-down + cards immediately
// follow the alert. Paired with fusion's CRITICAL-transition CloudEvent
// emission (see openddil-logistics-fusion-service _recompute_and_maybe_emit).
import { AlertTriangle, ChevronRight } from 'lucide-react';
import type { TacticalEvent } from '../hooks';
import { SyncingNotice } from './SyncingNotice';
import { classifySeverity, type SeverityAxis, type SeverityBand } from '../lib/eventSeverity';
import { isPostureEvent } from '../lib/posture';
import { collapseRepeats, describeTransition, eventCause } from '../lib/alertFeed';

// Map a CloudEvent's best-effort severity string to a feed colour.
//
// ADR-0035 class 6: NOT_MISSION_CAPABLE is a CM (records-compliance) value, not
// an operational one -- operational severity uses CRITICAL /
// NON_OPERATIONAL. It rides in the amber (degraded) bucket alongside the
// other CM statuses (MAJOR / MINOR), NOT the red bucket. Red stays
// reserved for genuine functional criticality. This keeps the alert-feed
// coloring consistent with the CM-DEGRADED cap applied in fusion. The
// configuration status badge (cmStatusBadge) now shows a critical
// discrepancy in red; this feed still colours it amber because the
// severity column here mixes CM and operational values.
function severityColors(band: SeverityBand): string {
  if (band === 'critical') return 'border-rose-500 bg-rose-500/10 text-rose-400';
  if (band === 'degraded' || band === 'deviates') return 'border-amber-500 bg-amber-500/10 text-amber-400';
  // ok and not_reported are both neutral: an unreported severity is not ok-green.
  return 'border-slate-500 bg-slate-800/50 text-slate-300';
}

const AXIS_TAG: Record<SeverityAxis, string | null> = {
  logistics: 'LOGISTICS',
  config: 'CONFIG',
  unknown: null,
};

// CloudEvent `type` is a reverse-DNS string; show the last segment.
function shortType(type: string): string {
  const parts = type.split('.');
  return parts.slice(-2).join('.') || type;
}

function formatTime(iso: string): string {
  if (!iso) return '--:--:--';
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleTimeString('en-US', { hour12: false });
}

/**
 * Sizing: shrink-0 + max-h on the outer panel, overflow-y-auto on the
 * inner events list. Empty state collapses to header + empty-state
 * text. The previous flex-grow + min-height combination reserved
 * ~250px of dark blank space in the maintainer view's right column
 * (which is a flex-col with overflow-y-auto where flex-grow doesn't
 * fill — collapses to min-content or worse) and pushed Inventory
 * below the viewport. Populated state grows up to the max, then
 * scrolls internally.
 *
 * Word the rationale without literal Tailwind class names — the
 * content scanner picks tokens like `min-h-bracket-150px-close` out
 * of comments and bakes them into the bundle as unused utilities.
 */
export default function AlertFeed({
  events: allEvents,
  isLoading = false,
  selectedAssetId,
  onSelectAsset,
}: {
  events: TacticalEvent[];
  isLoading?: boolean;
  selectedAssetId?: string;
  onSelectAsset?: (assetId: string) => void;
}) {
  const events = allEvents.filter((e) => !isPostureEvent(e.type));
  const rows = collapseRepeats(events);
  return (
    <div className="panel shrink-0 flex flex-col max-h-[280px] p-3">
      <h2 className="text-sm text-slate-400 tracking-wider uppercase mb-2 flex items-center shrink-0">
        <AlertTriangle className="w-4 h-4 mr-2" /> Tactical Event Feed
      </h2>
      <div className="overflow-y-auto space-y-2 text-xs font-mono pr-2">
        {/* syncing -> genuinely empty -> events; syncing never falls
            through to the empty copy (cold-start race). */}
        {isLoading && <SyncingNotice label="Syncing events…" />}
        {!isLoading && events.length === 0 && (
          <div className="text-slate-500 border border-slate-700 bg-slate-800/50 p-2">
            No tactical events. Awaiting CM / logistics transitions.
          </div>
        )}
        {!isLoading && rows.map((row) => {
          const e = row.event;
          const transition = describeTransition(e);
          const cause = eventCause(e);
          const isOtherAsset = !!selectedAssetId && !!e.subject && e.subject !== selectedAssetId;
          const isClickable = !!onSelectAsset && !!e.subject;
          const sev = classifySeverity(e.severity);
          const axisTag = AXIS_TAG[sev.axis];
          const baseColors = severityColors(sev.band);
          // Cross-asset rows get a slight background overlay + opacity nudge
          // so they read as "look elsewhere" affordances without burying
          // the severity colour. Same-asset rows render flat.
          const otherTint = isOtherAsset ? 'bg-slate-900/30 ring-1 ring-slate-600/40' : '';
          const cursor = isClickable ? 'cursor-pointer hover:bg-slate-700/40' : '';
          return (
            <div
              key={e.id}
              role={isClickable ? 'button' : undefined}
              tabIndex={isClickable ? 0 : undefined}
              onClick={() => isClickable && e.subject && onSelectAsset(e.subject)}
              onKeyDown={(ev) => {
                if (!isClickable || !e.subject) return;
                if (ev.key === 'Enter' || ev.key === ' ') {
                  ev.preventDefault();
                  onSelectAsset(e.subject);
                }
              }}
              className={`p-2 border-l-2 text-xs mb-2 transition-all ${baseColors} ${otherTint} ${cursor}`}
            >
              <div className="flex justify-between">
                <span className="font-bold flex items-center">
                  {isOtherAsset && (
                    <ChevronRight className="w-3 h-3 mr-1 opacity-70" aria-label="Switch to this asset" />
                  )}
                  {shortType(e.type)}
                </span>
                <span className="opacity-50">
                  {row.count > 1 && (
                    <span
                      className="mr-1 px-1 border border-current rounded-sm"
                      data-testid={`alert-repeat-${e.id}`}
                      title={`${row.count} times since ${formatTime(row.firstTime)}`}
                    >
                      ×{row.count}
                    </span>
                  )}
                  [{formatTime(e.time)}]
                </span>
              </div>
              <div className="opacity-80 mt-0.5">
                {e.subject}
                {transition ? (
                  <span className="ml-2 opacity-70">— {transition}</span>
                ) : e.severity ? (
                  <span className="ml-2 opacity-70">
                    —{' '}
                    {axisTag && (
                      <span
                        data-testid={`alert-axis-${e.id}`}
                        className="mr-1 px-1 border border-current rounded-sm text-[9px] tracking-wider"
                      >
                        {axisTag}
                      </span>
                    )}
                    {e.severity}
                  </span>
                ) : null}
              </div>
              {cause && (
                <div className="opacity-70 truncate" title={cause}>
                  {cause}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
