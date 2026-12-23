import type { EffectorLaunch } from '../hooks';

const OUTCOME_LABELS: Record<string, string> = {
  entity_impact: 'entity impact',
  ground_impact: 'ground impact',
  detonated: 'detonated',
  dud: 'dud',
  other: 'other',
  unresolved: 'unresolved (no termination seen)',
};

export function outcomeLabel(terminalState: string | null): string {
  if (terminalState === null) return 'in flight';
  return OUTCOME_LABELS[terminalState] ?? terminalState;
}

export interface EffectorCounts {
  expended: number;
  inFlight: number;
  unresolved: number;
}

/** expended = sum(quantity); unresolved = terminal_state 'unresolved'.

 *  inFlight is not derived from launches: the caller passes the count of
 *  in-flight munition_track rows (ADR-0049). */
export function effectorCounts(launches: EffectorLaunch[], inFlight = 0): EffectorCounts {
  let expended = 0;
  let unresolved = 0;
  for (const l of launches) {
    expended += l.quantity;
    if (l.terminalState === 'unresolved') unresolved += 1;
  }
  return { expended, inFlight, unresolved };
}
