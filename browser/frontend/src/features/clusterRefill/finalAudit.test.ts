/** Final 3.1.4 audit (audit63/final314 r1) items on the cluster refill: each test failed before its fix. */
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { refillJobs, refillRequestKey, refillSkipReason, restoreRefilledPanels, staleRefills } from './useClusterRefill';

function state(over: Record<string, unknown> = {}): any {
  return {
    chrom: 'chr1', start: 1000, end: 5000, clusterRefill: true, clusterRefillMaxDistance: 0.5,
    clusterPatterns: {}, clusterCentroids: { 0: [0, 1], 1: [1, 0] }, clusterPeakWidths: [2],
    clusterPeakRegions: [{ start: 2000, end: 2020, mode: 'accessibility' }],
    clusterAssignments: { A: { a: 0, b: 1 }, B: { x: 0, y: 1 } }, clusterFocus: {}, clusterRefillInfo: {},
    activeClusterTreeNodeId: null, clusterTreeNodes: {}, filteredReadIds: {},
    clusterLabelSpace: { A: 'fit:1', B: 'fit:1' }, clusterModelLabelSpace: 'fit:1', clusterModelSignature: 'sig',
    clusterModelFitKeys: null, clusterFeatureRules: [],
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }, { id: 'pB', contentType: 'dataset', datasetId: 'B' }],
    spanningOnly: false, minFootprints: 5, dynamicOverlapMode: 'aggressive', subnucleosomalThreshold: 90,
    accessibilityThreshold: 0.5, analysisSampleSeed: 'seed', datasets: [], signalFilters: undefined,
    activeColormap: { qualityFilters: [] }, hideTerminalGaps: true, terminalGapThreshold: 500,
    ...over,
  };
}

describe('#1 a matched fit refills only the panels its own fit labelled', () => {
  it('skips a panel that shares the numbers but not the model, with a reason', () => {
    // Fit B was matched to A's numbers (same label space); the stored centroids are B's.
    const s = state({ clusterFocus: { A: new Set([0]), B: new Set([0]) }, clusterModelFitKeys: ['B'] });
    expect(refillRequestKey(s, 'A')).toBeNull();
    expect(refillRequestKey(s, 'B')).not.toBeNull();
    expect(refillJobs(s).map(j => j.keys)).toEqual([['B']]);
    expect(refillSkipReason(s, 'A')).toMatch(/another fit/);
    expect(refillSkipReason(s, 'B')).toBeNull();
    // A fit that was not matched (no list): every panel in its label space, as before.
    expect(refillJobs(state({ clusterFocus: { A: new Set([0]), B: new Set([0]) } }))).toHaveLength(2);
  });
});

describe('#2 an empty refill keeps the panel in its fit', () => {
  beforeEach(() => {
    useBrowserStore.setState({ clusterAssignments: {}, clusterLabelSpace: {}, clusterRefillInfo: {}, clusterOrder: {} } as any);
  });

  it('stays current with no eligible reads, and gives back the fit and its label space', () => {
    const base = { a: 0, b: 1 };
    const s0 = state({ clusterFocus: { A: new Set([0]) } });
    const requestKey = refillRequestKey(s0, 'A')!;
    const written = {};
    const info = { A: { requestKey, total: 0, counts: {}, added: 0, base, written, labelSpace: 'fit:1' } };
    const s = { ...s0, clusterAssignments: { ...s0.clusterAssignments, A: written }, clusterRefillInfo: info };
    // Eligibility follows the preserved fit: the empty pass is current, not stale.
    expect(refillRequestKey(s, 'A')).toBe(requestKey);
    expect(staleRefills(s)).toEqual([]);
    expect(refillJobs(s)).toEqual([]);
    // Restoring it (cluster shown again, refill off) brings the fit's labels back in the fit's label space.
    useBrowserStore.getState().setClusterAssignments('A', base, { mirror: false, labelSpace: 'fit:1' });
    useBrowserStore.getState().setClusterAssignments('A', {}, { mirror: false, labelSpace: 'fit:1' });
    const w = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefillInfo: { A: { ...info.A, written: w } } } as any);
    restoreRefilledPanels(['A']);
    expect(useBrowserStore.getState().clusterAssignments.A).toEqual(base);
    expect(useBrowserStore.getState().clusterLabelSpace.A).toBe('fit:1');
    // Refill off does the same.
    useBrowserStore.getState().setClusterAssignments('A', {}, { mirror: false, labelSpace: 'fit:1' });
    const w2 = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefill: true, clusterRefillInfo: { A: { ...info.A, written: w2 } } } as any);
    useBrowserStore.getState().setClusterRefill(false);
    expect(useBrowserStore.getState().clusterAssignments.A).toEqual(base);
    expect(useBrowserStore.getState().clusterLabelSpace.A).toBe('fit:1');
  });
});

describe('#3 merging is refused while a refill holds a panel', () => {
  it('leaves the fit, the refilled labels and the undo log alone, and says why', async () => {
    const { refillHoldsAssignments, REFILL_MERGE_REFUSAL } = await import('./clusterRefill');
    useBrowserStore.setState({ clusterAssignments: {}, clusterLabelSpace: {}, clusterRefillInfo: {}, clusterOrder: {},
      clusterFocus: {}, selectedClusters: {}, clusterMergeLog: null } as any);
    const st = useBrowserStore.getState();
    st.setClusterAssignments('A', { a: 0, b: 1, c: 2 }, { mirror: false, labelSpace: 'fit:1' });
    const base = useBrowserStore.getState().clusterAssignments.A;
    st.setClusterAssignments('A', { a: 0, b: 1, n: 1 }, { mirror: false, labelSpace: 'fit:1' });   // the pass's
    const written = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterFocus: { A: new Set([0, 1]) }, selectedClusters: { A: new Set([0, 1]) },
      clusterRefillInfo: { A: { requestKey: 'k', total: 3, counts: {}, added: 1, base, written, labelSpace: 'fit:1' } } } as any);
    expect(refillHoldsAssignments(useBrowserStore.getState())).toBe(true);
    expect(useBrowserStore.getState().mergeSelectedClusters(['A'])).toBe(0);
    expect(useBrowserStore.getState().clusterAssignments.A).toBe(written);
    expect(useBrowserStore.getState().clusterRefillInfo.A.base).toBe(base);
    expect(REFILL_MERGE_REFUSAL).toMatch(/Fill from all reads/);
    // No refill holding the panel: the merge runs as before.
    useBrowserStore.setState({ clusterRefillInfo: {} } as any);
    expect(refillHoldsAssignments(useBrowserStore.getState())).toBe(false);
    expect(useBrowserStore.getState().mergeSelectedClusters(['A'])).toBe(1);
  });
});

describe('#11 the refill waits for confirmed layer-quality settings', () => {
  it('starts no pass while a settings write is pending, and a confirmation is a new pass', async () => {
    const { useConfirmedQualityFilters } = await import('../../hooks/useQualityFilterSync');
    const rule = { layer: 'msp', qualityName: 'aq', minValue: 100, enabled: true };
    const shown = JSON.stringify([{ layer: 'msp', quality_name: 'aq', min_value: 100 }]);
    const s = state({ clusterFocus: { A: new Set([0]) }, activeColormap: { qualityFilters: [rule] } });
    try {
      useConfirmedQualityFilters.setState({ key: shown, revision: 3, pending: 1, failed: null });
      expect(refillJobs(s)).toEqual([]);
      useConfirmedQualityFilters.setState({ pending: 0 });
      const before = refillRequestKey(s, 'A');
      expect(refillJobs(s)).toHaveLength(1);
      // The server's settings changed (a confirmation): the pass computed before it no longer applies.
      useConfirmedQualityFilters.setState({ revision: 4 });
      expect(refillRequestKey(s, 'A')).not.toBe(before);
      // Shown rules the server hasn't confirmed: no pass.
      useConfirmedQualityFilters.setState({ key: '[]' });
      expect(refillJobs(s)).toEqual([]);
    } finally {
      useConfirmedQualityFilters.setState({ key: null, revision: 0, pending: 0, failed: null });
    }
  });
});

describe('#12 an edited cluster rule is a new pass', () => {
  it('puts the feature rules into the refill identity', () => {
    const rule = { id: 'r', kind: 'nucleosome', minSize: 90 };
    const s = state({ clusterFocus: { A: new Set([0]) }, clusterFeatureRules: [rule] });
    expect(refillRequestKey({ ...s, clusterFeatureRules: [{ ...rule, minSize: 160 }] }, 'A')).not.toBe(refillRequestKey(s, 'A'));
  });
});

describe('final r2: a history restore does not inherit an earlier pass\'s label space', () => {
  it('records the restored fit\'s space, so showing all clusters and hiding again refills', async () => {
    const { applyRefillResult } = await import('./useClusterRefill');
    const st = useBrowserStore.getState();
    useBrowserStore.setState({ ...state(), clusterAssignments: {}, clusterLabelSpace: {}, clusterRefillInfo: {}, clusterOrder: {},
      clusterTreeNodes: {}, activeClusterTreeNodeId: null, panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }] } as any);
    // A pass of the k=3 fit (space fit:k3) is still recorded for A.
    st.setClusterAssignments('A', { a: 0, b: 1, c: 2 }, { mirror: false, labelSpace: 'fit:k3' });
    const oldWritten = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefillInfo: { A: { requestKey: 'old', total: 3, counts: {}, added: 0,
      base: { a: 0 }, written: oldWritten, labelSpace: 'fit:k3' } } } as any);
    // History jumps back to the k=2 fit (space fit:k2), C0 focused.
    st.setClusterAssignments('A', { a: 0, b: 1 }, { mirror: false, labelSpace: 'fit:k2' });
    useBrowserStore.setState({ clusterModelLabelSpace: 'fit:k2', clusterFocus: { A: new Set([0]) } } as any);
    const [job] = refillJobs(useBrowserStore.getState() as any);
    expect(job).toBeTruthy();
    applyRefillResult(job, { results: { A: { assignments: { a: 0, b: 1, n: 0 }, working_count: 3 } } });
    expect(useBrowserStore.getState().clusterRefillInfo.A.labelSpace).toBe('fit:k2');
    // Show all: the fit comes back in its own space, and hiding again asks for a pass.
    useBrowserStore.setState({ clusterFocus: {} } as any);
    restoreRefilledPanels(staleRefills(useBrowserStore.getState() as any));
    expect(useBrowserStore.getState().clusterLabelSpace.A).toBe('fit:k2');
    useBrowserStore.setState({ clusterFocus: { A: new Set([0]) } } as any);
    expect(refillJobs(useBrowserStore.getState() as any)).toHaveLength(1);
  });
});
