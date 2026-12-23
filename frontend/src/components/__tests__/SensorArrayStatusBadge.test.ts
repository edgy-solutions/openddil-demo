// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { statusBadge } from '../SensorArrayView';
import { NOT_YET } from '../../lib/notYetKnown';

describe('statusBadge', () => {
  it('shows not-yet-known in slate, not green NOMINAL, with no element selected', () => {
    const b = statusBadge(undefined);
    expect(b.label).toBe(NOT_YET);
    expect(b.className).toContain('text-slate-');
    expect(b.className).not.toContain('green');
  });

  it('does the same for a selected element with an empty label', () => {
    expect(statusBadge({ label: '', class: '' }).label).toBe(NOT_YET);
  });

  it('keeps a real label and its class', () => {
    expect(statusBadge({ label: 'NOMINAL', class: 'bg-green-500/20 text-green-400' }))
      .toEqual({ label: 'NOMINAL', className: 'bg-green-500/20 text-green-400' });
  });
});
