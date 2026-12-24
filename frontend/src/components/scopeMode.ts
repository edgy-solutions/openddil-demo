import type { ScopeMode } from './ScopeControl';

/** The count-based rule in one place, so the component and its tests share
 *  a single source of truth instead of two copies of the same branching. */
export function scopeMode(available: string[]): ScopeMode {
  if (available.length > 1) return 'selector';
  if (available.length === 1) return 'label';
  return 'empty';
}
