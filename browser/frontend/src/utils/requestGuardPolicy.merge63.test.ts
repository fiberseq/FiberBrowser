/** Merge audit 63 Codex r1 #15: an action's answer (filter by class, exact combination, graph carriers) computed under
 *  other read filters is not applied: requestGuard compares the read-policy key (Max gap included). */
import '../features/testSetup';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { requestGuard } from './featureClustering';
import { useReadActionsStore } from '../stores/readActionsStore';

describe('requestGuard and the read filters', () => {
  it('a Max gap or Min footprints change in flight makes the answer stale; nothing changed, it applies', () => {
    useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 200 } as never);
    expect(requestGuard('t1')()).toBe(true);
    const g = requestGuard('t2');
    useBrowserStore.setState({ terminalGapThreshold: 500 } as never);
    expect(g()).toBe(false);
    const h = requestGuard('t3');
    useBrowserStore.getState().setMinFootprints(9);
    expect(h()).toBe(false);
  });

  it('a Hide read in flight makes the answer stale with the undo history full (Codex r2 #15)', () => {
    useBrowserStore.setState({ _historyPointer: 29 } as never);
    const g = requestGuard('t4');
    useReadActionsStore.setState(st => ({ excludedReadIds: { ...st.excludedReadIds, ds: new Set(['r1']) } }));
    expect(useBrowserStore.getState()._historyPointer).toBe(29);
    expect(g()).toBe(false);
  });

  it('view: false (graph carriers): an undo step or a move in flight keeps the answer; a filter or input change does not', () => {
    const before = useBrowserStore.getState()._historyPointer;
    let opt = 'a';
    const g = requestGuard('t5', { view: false, inputs: () => opt });
    const v = requestGuard('t6');
    useBrowserStore.setState({ _historyPointer: before + 1, start: 1234 } as never);
    expect(g()).toBe(true);
    expect(v()).toBe(false);
    opt = 'b';
    expect(g()).toBe(false);
    opt = 'a';
    useBrowserStore.getState().setMinFootprints(3);
    expect(g()).toBe(false);
  });
});
