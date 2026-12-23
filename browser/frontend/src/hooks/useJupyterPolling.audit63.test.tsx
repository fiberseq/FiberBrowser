/**
 * Audit 63 C-20: the notebook mirror (get_feature_selection: hidden_reads, params, states_query) re-syncs when only a
 * Hide read, the class selection's parameters or the signal filters change.
 */
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const synced: unknown[] = [];
vi.mock('../api/jupyter', () => ({
  getJupyterState: vi.fn(async () => ({ version: 0 })),
  syncJupyterBrowserSettings: vi.fn(async (payload: unknown) => { synced.push(payload); return {}; }),
}));
vi.mock('../utils/publicMode', () => ({ isPublicMode: () => false }));

import { useJupyterPolling } from './useJupyterPolling';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useBrowserStore } from '../stores/browserStore';
import { selectionSnapshot } from '../features/hub/selectionParity';

function Probe() { useJupyterPolling(); return null; }

describe('useJupyterPolling (audit 63 C-20)', () => {
  it('re-syncs on a Hide read, a class-selection parameter and a signal filter change alone', async () => {
    vi.useFakeTimers();
    const host = document.createElement('div');
    const root = createRoot(host);
    act(() => root.render(<Probe />));
    const settle = async () => { await act(async () => { vi.advanceTimersByTime(2500); await Promise.resolve(); }); };
    await settle();
    const n0 = synced.length;
    act(() => useReadActionsStore.setState(st => ({ excludedReadIds: { ...st.excludedReadIds, ds1: new Set(['r1']) } })));
    await settle();
    expect(synced.length).toBeGreaterThan(n0);
    const n1 = synced.length;
    act(() => useBrowserStore.setState({ classSelectParams: { maxK: 7, notCovered: 'exclude' } } as never));
    await settle();
    expect(synced.length).toBeGreaterThan(n1);
    const n2 = synced.length;
    act(() => useBrowserStore.setState({ datasets: [{ id: 'd', signal_tags: true }] as never, signalFilters: { hideBackground: true, excludeUnscored: false, requireDetectable: false, requireStructure: false } } as never));
    await settle();
    expect(synced.length).toBeGreaterThan(n2);
    // Max gap alone (merge audit 63 Codex r1 #12): the selection's states_query carries it, so a change re-syncs.
    const n3 = synced.length;
    act(() => useBrowserStore.setState({ terminalGapThreshold: 200 } as never));
    await settle();
    expect(synced.length).toBeGreaterThan(n3);
    act(() => useBrowserStore.setState({ terminalGapThreshold: 500 } as never));
    await settle();
    // Every read filter explicit, defaults included (r2 #13), and with Spanning on the view (states_view).
    expect(selectionSnapshot(useBrowserStore.getState()).states_query).toMatchObject({ include_duplicates: 'false', include_qcfail: 'false',
      min_fp_quality: '0', spanning: 'false', max_terminal_gap: '500', min_footprints: '5' });
    expect(selectionSnapshot(useBrowserStore.getState())).not.toHaveProperty('states_view');
    const n4 = synced.length;
    act(() => useBrowserStore.setState({ spanningOnly: true, chrom: 'chr1', start: 100, end: 900 } as never));
    await settle();
    expect(synced.length).toBeGreaterThan(n4);
    const n5 = synced.length;
    act(() => useBrowserStore.setState({ start: 200 } as never));
    await settle();
    expect(synced.length).toBeGreaterThan(n5);
    expect(selectionSnapshot(useBrowserStore.getState())).toMatchObject({ states_query: { spanning: 'true' }, states_view: { chrom: 'chr1', start: 200, end: 900 } });
    act(() => useBrowserStore.setState({ spanningOnly: false } as never));
    act(() => root.unmount());
    vi.useRealTimers();
  });
});
