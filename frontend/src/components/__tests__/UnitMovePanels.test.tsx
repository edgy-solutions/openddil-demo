// @vitest-environment jsdom
// UnitMovePanels -- what it hands its hooks from one render to the next. The panel
// re-renders once a second (the posture clock), so a list rebuilt on every render
// reaches three subscriptions once a second.
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const calls = vi.hoisted(() => ({
  transitions: [] as string[][],
  launches: [] as string[][],
  resupply: [] as string[][],
  parts: [] as string[][],
}));

vi.mock('../../hooks', () => {
  const none = () => ({ data: [] });
  return {
    usePostureTransitions: (ids: string[]) => { calls.transitions.push(ids); return none(); },
    useEffectorLaunchesFor: (ids: string[]) => { calls.launches.push(ids); return none(); },
    useEffectorResupply: (ids: string[]) => { calls.resupply.push(ids); return none(); },
    usePartsAvailability: (ids: string[]) => { calls.parts.push(ids); return none(); },
    useAllCmState: none,
    useAllLogisticsStatus: none,
    useFleetAssets: none,
    useLinkStatus: none,
    useCmState: none,
    useEdgeBuffer: none,
    useLogisticsStatus: none,
  };
});

import { UnitMovePanels } from '../MovePanel';
import { __setMoveInputsForTest } from '../../deployment';

afterEach(() => {
  cleanup();
  __setMoveInputsForTest(undefined);
  for (const list of Object.values(calls)) list.length = 0;
});

function renderTwice() {
  const view = render(<UnitMovePanels tierKind="region" />);
  view.rerender(<UnitMovePanels tierKind="region" />);
  return view;
}

describe('UnitMovePanels, the member list across renders', () => {
  it('no move inputs delivered: the hooks get one and the same empty list', () => {
    __setMoveInputsForTest(undefined);
    const { container } = renderTwice();
    expect(container.textContent).toContain('Move inputs not delivered by this deployment');
    for (const list of [calls.transitions, calls.launches, calls.resupply]) {
      expect(list).toHaveLength(2);
      expect(list[0]).toEqual([]);
      expect(list[1]).toBe(list[0]);
    }
  });

  it('inputs with no unit declared: the same, and the panel says so', () => {
    __setMoveInputsForTest({ declaredLoad: {}, standards: {}, units: [] } as never);
    const { container } = renderTwice();
    expect(container.textContent).toContain('No units declared for move tracking (movement.units)');
    for (const list of [calls.transitions, calls.launches, calls.resupply]) {
      expect(list).toHaveLength(2);
      expect(list[1]).toBe(list[0]);
    }
  });

  it('new inputs give a new list', () => {
    __setMoveInputsForTest({ declaredLoad: {}, standards: {}, units: [] } as never);
    const view = render(<UnitMovePanels tierKind="region" />);
    __setMoveInputsForTest({ declaredLoad: {}, standards: {}, units: [] } as never);
    view.rerender(<UnitMovePanels tierKind="region" />);
    expect(calls.transitions).toHaveLength(2);
    expect(calls.transitions[1]).not.toBe(calls.transitions[0]);
  });
});
