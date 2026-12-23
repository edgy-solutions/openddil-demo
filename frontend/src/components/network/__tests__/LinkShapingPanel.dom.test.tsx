// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { LinkShapingPanel } from '../LinkShapingPanel';
import { NOT_YET } from '../../../lib/notYetKnown';
import type { LinkControlStatus, LinkToxics } from '../../../lib/linkControl';

const ZERO: LinkToxics = { latency_ms: 0, jitter_ms: 0, bandwidth_kb_s: 0 };

function setup(over: { toxics?: LinkToxics | null; enabled?: boolean | null; status?: LinkControlStatus } = {}) {
  const onApply = vi.fn();
  const onSetEnabled = vi.fn();
  render(
    <LinkShapingPanel
      id="lk"
      toxics={over.toxics === undefined ? ZERO : over.toxics}
      enabled={over.enabled === undefined ? true : over.enabled}
      status={over.status ?? 'ready'}
      onApply={onApply}
      onSetEnabled={onSetEnabled}
    />,
  );
  return { onApply, onSetEnabled };
}
const tile = (name: string) => document.querySelector(`[data-preset="${name}"]`) as HTMLElement;
const btn = (name: string) => screen.getByRole('button', { name });

afterEach(cleanup);

describe('LinkShapingPanel', () => {
  it('a tile selects the draft only; APPLY commits the full state', () => {
    const { onApply, onSetEnabled } = setup();
    fireEvent.click(tile('CONTESTED'));
    expect(tile('CONTESTED').getAttribute('aria-checked')).toBe('true');
    expect(onApply).not.toHaveBeenCalled();
    expect(screen.getByTestId('shaping-state').textContent).toContain('Unsaved');
    fireEvent.click(btn('APPLY'));
    expect(onApply).toHaveBeenCalledWith({ latency_ms: 300, jitter_ms: 80, bandwidth_kb_s: 256 });
    expect(onSetEnabled).not.toHaveBeenCalled();
  });

  it('a slider change shows CUSTOM and deselects every tile', () => {
    setup();
    expect(screen.queryByTestId('profile-custom')).toBeNull();
    fireEvent.change(document.getElementById('lk-latency')!, { target: { value: '500' } });
    expect(screen.getByTestId('profile-custom')).not.toBeNull();
    for (const n of ['NOMINAL', 'CONTESTED', 'DEGRADED', 'SEVERED']) {
      expect(tile(n).getAttribute('aria-checked')).toBe('false');
    }
  });

  it('CLEAR sends zeros immediately', () => {
    const { onApply } = setup({ toxics: { latency_ms: 300, jitter_ms: 80, bandwidth_kb_s: 256 } });
    fireEvent.click(btn('CLEAR'));
    expect(onApply).toHaveBeenCalledWith(ZERO);
  });

  it('SEVERED + APPLY switches the link off', () => {
    const { onApply, onSetEnabled } = setup();
    fireEvent.click(tile('SEVERED'));
    fireEvent.click(btn('APPLY'));
    expect(onSetEnabled).toHaveBeenCalledWith(false);
    expect(onApply).toHaveBeenCalledWith(ZERO);
  });

  it('forbidden: controls disabled; nothing is sent', () => {
    const { onApply, onSetEnabled } = setup({ status: 'forbidden' });
    expect((btn('APPLY') as HTMLButtonElement).disabled).toBe(true);
    expect((tile('NOMINAL') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(btn('APPLY'));
    expect(onApply).not.toHaveBeenCalled();
    expect(onSetEnabled).not.toHaveBeenCalled();
  });

  it('the packet slicer is disabled, tagged, and never sends', () => {
    const { onApply } = setup();
    const sw = screen.getByRole('switch', { name: 'Packet slicer' }) as HTMLButtonElement;
    expect(sw.disabled).toBe(true);
    expect(document.body.textContent).toContain('NOT IN PEP YET');
    fireEvent.click(sw);
    fireEvent.click(btn('APPLY'));
    expect(onApply).toHaveBeenCalledWith(ZERO);
  });

  describe('unknown inputs', () => {
    const presets = ['NOMINAL', 'CONTESTED', 'DEGRADED', 'SEVERED'];
    const checked = () => presets.filter((n) => tile(n).getAttribute('aria-checked') === 'true');
    const badge = (k: string) => document.querySelector(`[data-badge="${k}"]`)!.textContent;

    it('toxics null: readouts show the not-yet-known glyph and no preset is selected', () => {
      const { onApply, onSetEnabled } = setup({ toxics: null });
      expect(badge('bw')).toBe(NOT_YET);
      expect(badge('lat')).toBe(NOT_YET);
      expect(badge('jit')).toBe(NOT_YET);
      expect(checked()).toEqual([]);
      expect(screen.queryByTestId('profile-custom')).toBeNull();
      expect((document.getElementById('lk-bandwidth') as HTMLInputElement).value).toBe('0');
      fireEvent.click(btn('APPLY'));
      fireEvent.click(tile('NOMINAL'));
      expect(onApply).not.toHaveBeenCalled();
      expect(onSetEnabled).not.toHaveBeenCalled();
    });

    it('toxics null: the readouts do not read as 0 ms or UNLIMITED', () => {
      setup({ toxics: null });
      for (const k of ['bw', 'lat', 'jit']) {
        expect(badge(k)).not.toMatch(/0 ms|UNLIMITED|none/);
      }
    });

    it('enabled null: the link does not read as up, nor as severed', () => {
      setup({ enabled: null });
      expect(checked()).toEqual([]);
      expect(screen.queryByText(/Link severed/)).toBeNull();
      expect(screen.queryByTestId('profile-custom')).toBeNull();
    });

    it('enabled null: APPLY after a slider edit sends the toxics and never touches the toggle', () => {
      const { onApply, onSetEnabled } = setup({ enabled: null });
      fireEvent.change(document.getElementById('lk-latency')!, { target: { value: '500' } });
      fireEvent.click(btn('APPLY'));
      expect(onApply).toHaveBeenCalledTimes(1);
      expect(onSetEnabled).not.toHaveBeenCalled();
    });

    it('CLEAR still sends real zeros', () => {
      const { onApply } = setup({ enabled: null });
      fireEvent.click(btn('CLEAR'));
      expect(onApply).toHaveBeenCalledWith(ZERO);
    });
  });
});
