/** clusterRefillRunning: a refill pass marks its panels while it runs, and clears them when it lands or is aborted
 * (the signal progress feedback reads). */
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';

const pending: Array<{ resolve: (v: unknown) => void; signal: AbortSignal; publish?: boolean }> = [];
vi.mock('../../api/clustering', async (orig) => ({
  ...(await orig<typeof import('../../api/clustering')>()),
  assignToClusters: vi.fn((..._args: unknown[]) => new Promise((resolve, reject) => {
    const opts = _args[9] as { signal: AbortSignal; publish?: boolean };
    pending.push({ resolve, signal: opts.signal, publish: opts.publish });
    opts.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
  })),
}));

import { markRefillRunning, refillJobs, REFILL_WARMUP_MS, useClusterRefill, warmRefillJobs } from './useClusterRefill';
import { setClusteringBusy, useAnalysisProgress } from '../../utils/progressiveAnalysis';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function Host() { useClusterRefill(); return null; }

function base(): any {
  return {
    chrom: 'chr1', start: 1000, end: 5000, clusterRefill: true, clusterRefillMaxDistance: 0.5,
    clusterPatterns: {}, clusterCentroids: { 0: [0, 1], 1: [1, 0] }, clusterPeakWidths: [2],
    clusterPeakRegions: [{ start: 2000, end: 2020, mode: 'accessibility' }],
    clusterAssignments: { A: { a: 0, b: 1 } }, clusterFocus: {}, clusterRefillInfo: {}, clusterRefillRunning: {},
    clusterPreparationSamples: {},
    activeClusterTreeNodeId: null, clusterTreeNodes: {}, filteredReadIds: {},
    clusterLabelSpace: { A: 'fit:1' }, clusterModelLabelSpace: 'fit:1', clusterModelSignature: 'sig',
    clusterModelFitKeys: null, clusterFeatureRules: [],
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }],
    spanningOnly: false, minFootprints: 5, dynamicOverlapMode: 'aggressive', subnucleosomalThreshold: 90,
    accessibilityThreshold: 0.5, analysisSampleSeed: 'seed', datasets: [], signalFilters: undefined,
    activeColormap: { qualityFilters: [] }, hideTerminalGaps: true, terminalGapThreshold: 500,
  };
}

describe('clusterRefillRunning', () => {
  beforeEach(() => {
    pending.length = 0;
    useAnalysisProgress.setState({ progress: null, activeKind: null, clusteringBusy: false });
    useBrowserStore.setState(base());
  });

  it('markRefillRunning sets and clears panels', () => {
    markRefillRunning(['A', 'B'], true);
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({ A: {}, B: {} });
    markRefillRunning(['A'], false);
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({ B: {} });
  });

  it('is set while a pass runs and cleared when it lands, or when it is aborted', async () => {
    const root = createRoot(document.createElement('div'));
    act(() => { root.render(<Host />); });
    act(() => { useBrowserStore.setState({ clusterFocus: { A: new Set([0]) } }); });
    expect(refillJobs(useBrowserStore.getState() as any)).toHaveLength(1);
    expect(pending).toHaveLength(1);
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({ A: {} });
    await act(async () => { pending[0].resolve({ results: { A: { assignments: { a: 0, c: 0 }, working_count: 3 } } }); });
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({});
    // Another pass (another distance cutoff), then the focus is cleared: aborted, and cleared.
    act(() => { useBrowserStore.setState({ clusterRefillMaxDistance: 0.3 }); });
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({ A: {} });
    await act(async () => { useBrowserStore.setState({ clusterFocus: {} }); });
    expect(pending.at(-1)!.signal.aborted).toBe(true);
    expect(useBrowserStore.getState().clusterRefillRunning).toEqual({});
    act(() => { root.unmount(); });
  });

  it('warms the first hide\'s pass after a fit (unpublished), and the hide\'s pass follows the warm-up', async () => {
    vi.useFakeTimers();
    try {
      const root = createRoot(document.createElement('div'));
      act(() => { root.render(<Host />); });
      expect(warmRefillJobs(useBrowserStore.getState() as any)).toHaveLength(1);
      expect(pending).toHaveLength(0);
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(1);
      expect(pending[0].publish).toBe(false);
      // Not a refill: no panel is marked running, no label changes.
      expect(useBrowserStore.getState().clusterRefillRunning).toEqual({});
      // The first hide while the warm-up runs: its pass waits for it, then is sent (published).
      act(() => { useBrowserStore.setState({ clusterFocus: { A: new Set([0]) } }); });
      expect(useBrowserStore.getState().clusterRefillRunning).toEqual({ A: {} });
      expect(pending).toHaveLength(1);
      expect(pending[0].signal.aborted).toBe(false);
      await act(async () => { pending[0].resolve({ results: {} }); });
      expect(pending).toHaveLength(2);
      expect(pending[1].publish).toBeUndefined();
      await act(async () => { pending[1].resolve({ results: { A: { assignments: { a: 0, c: 0 }, working_count: 3 } } }); });
      expect(useBrowserStore.getState().clusterRefillRunning).toEqual({});
      expect(useBrowserStore.getState().clusterAssignments.A).toMatchObject({ a: 0, c: 0 });
      // The same pass is not warmed again, nor is a pan's (once per fit, at the view it landed in) ...
      act(() => { useBrowserStore.setState({ clusterFocus: {} }); });
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(2);
      const view = useBrowserStore.getState();
      act(() => { useBrowserStore.setState({ start: view.start + 10, end: view.end + 10 }); });
      expect(warmRefillJobs(useBrowserStore.getState() as any)).toHaveLength(1);
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(2);
      // ... but a new fit's is.
      act(() => { useBrowserStore.setState({ clusterModelSignature: 'sig2' }); });
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(3);
      expect(pending[2].publish).toBe(false);
      act(() => { root.unmount(); });
    } finally {
      vi.useRealTimers();
    }
  });

  it('skips warm-up during active cluster refinement and on displayed-reads preview fits', async () => {
    const { setClusterRefiningActive } = await import('../../utils/clusterRunner');
    try {
      setClusterRefiningActive(true);
      expect(warmRefillJobs(useBrowserStore.getState() as any)).toEqual([]);
      setClusterRefiningActive(false);

      useBrowserStore.setState({
        clusterPreparationSamples: {
          A: {
            dataset_id: 'A', result_key: 'A', chrom: 'chr1', start: 1000, end: 5000,
            method: 'displayed_reads_v1', sample_seed: 'seed', target_names: 2,
            selected_names: 2, total_alignments: 2, prepared_reads: 2, used: 2, fingerprint: 'display:1:A',
          },
        },
      } as any);
      expect(warmRefillJobs(useBrowserStore.getState() as any)).toEqual([]);
    } finally {
      setClusterRefiningActive(false);
    }
  });

  it('skips refill warm-up while clustering is running or on a preview fit, and resumes after cancellation', async () => {
    expect(warmRefillJobs(base() as any, {}, { revision: 0, ready: true }, true)).toEqual([]);
    expect(warmRefillJobs({
      ...base(),
      clusterPreparationSamples: { A: { method: 'displayed_reads_v1' } },
    } as any)).toEqual([]);
    // Displayed-only fits suppress eager background warm-up scans while keeping on-demand
    // refill active whenever the user hides or focuses a cluster.
    const displayedOnlyState = {
      ...base(),
      clusterPreparationSamples: { A: { method: 'displayed_only_v1' } },
    };
    expect(warmRefillJobs(displayedOnlyState as any)).toEqual([]);
    expect(refillJobs({ ...displayedOnlyState, clusterFocus: { A: new Set([0]) } } as any)).toHaveLength(1);
    // A canceled clustering run leaves progress non-null (refining:false) with activeKind:null and clusteringBusy:false:
    // warm-ups must remain eligible rather than staying suppressed forever.
    vi.useFakeTimers();
    try {
      setClusteringBusy(true);
      const root = createRoot(document.createElement('div'));
      act(() => { root.render(<Host />); });
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(0);
      act(() => {
        useAnalysisProgress.setState({
          progress: { kind: 'cluster', refining: false, text: 'Stopped' },
          activeKind: null,
          clusteringBusy: false,
        });
      });
      await act(async () => { vi.advanceTimersByTime(REFILL_WARMUP_MS + 10); });
      expect(pending).toHaveLength(1);
      expect(pending[0].publish).toBe(false);
      act(() => { root.unmount(); });
    } finally {
      vi.useRealTimers();
    }
  });
});
