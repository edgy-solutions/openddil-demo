import type { MemberInput } from './MovePanel';

export const PHASE_RANK: Record<string, number> = { march_ordered: 0, moving: 1, emplacing: 2, emplaced: 3 };

/** The unit's phase is its least advanced member phase. */
export function unitPhase(members: MemberInput[]): string | null {
  let best: string | null = null;
  for (const m of members) {
    if (!m.episode) continue;
    const p = m.episode.phase;
    if (best === null || (PHASE_RANK[p] ?? 0) < (PHASE_RANK[best] ?? 0)) best = p;
  }
  return best;
}
