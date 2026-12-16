/**
 * Codex round 4 findings fixed on this branch; each checked red on 2ffd7b28e (co/red5).
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { createTestStore } from '../stores/__tests__/helpers';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';

let store: ReturnType<typeof createTestStore>;
const panel = (id: string, datasetId: string, extra: Record<string, unknown> = {}) =>
  ({ id, contentType: 'dataset', datasetId, stateKey: datasetId, subTracks: [], collapsed: false, ...extra });
beforeEach(() => {
  localStorage.clear();
  store = createTestStore();
  store.setState({ chrom: 'chr1', start: 100, end: 900, currentGenome: 'test', selectedDatasets: new Set(),
    datasets: [{ id: 'A', label: 'A' }, { id: 'B', label: 'B' }, { id: 'C', label: 'C' }], selectedPeaks: new Set(),
    panels: [panel('pc', 'C'), panel('pa', 'A'), panel('pb', 'B')], filteredReadIds: {}, clusterFocus: {}, selectedClusters: {},
    jupyterReadFilter: {}, clusterTreeNodes: {}, activeClusterTreeNodeId: null } as never);
  useReadActionsStore.setState({ excludedReadIds: {} });
  useSplitPanelStore.setState({ reads: {} } as never);
});

describe('r4 #1 a pooled sort never reverses a targeted panel', () => {
  it('the orders of every targeted panel are written together (one already in its order too)', () => {
    store.setState({ clusterLabelSpace: { A: 'f', B: 'f', C: 'f' },
      clusterAssignments: { A: { a0: 0, a1: 1 }, B: { b1: 1, b2: 2 }, C: { c0: 0, c2: 2 } },
      clusterOrder: { A: [0, 1], B: [2, 1], C: [0, 2] } } as never);
    // The sort's pooled order is [2,1,0]: A must become [1,0], B keeps [2,1].
    store.getState().setClusterOrders({ A: [1, 0], B: [2, 1] });
    expect(store.getState().clusterOrder.B).toEqual([2, 1]);
    expect(store.getState().clusterOrder.A).toEqual([1, 0]);
  });
});

describe('r4 #3 the display scope matches identities as the read track does', () => {
  const aid = (q: string, rec = 'r:0', row = 0, placement = 'primary') => `lift-cohort:v1 ${JSON.stringify([`lib|${q}`, q, rec, row, placement])}`;
  it('hiding a native segment hides only it; hiding a placement never hides its sibling', async () => {
    const { assignmentsInScope } = await import('./panelDisplayScope');
    expect(assignmentsInScope({ m_1: 0, m_2: 1 }, { exclude_read_ids: ['m_1'] })).toEqual({ m_2: 1 });
    const a = aid('m', 'r:0', 0), b = aid('m', 'r:0', 1);
    expect(assignmentsInScope({ [a]: 0, [b]: 1 }, { exclude_read_ids: [a] })).toEqual({ [b]: 1 });
  });
  it('a QNAME filter with a focus on one placement shows that placement, not none', async () => {
    const { panelDisplayScope } = await import('./panelDisplayScope');
    const a = aid('m', 'r:0', 0), b = aid('m', 'r:0', 1);
    store.setState({ clusterAssignments: { A: { [a]: 0, [b]: 1 } }, clusterFocus: { A: new Set([0]) },
      filteredReadIds: { A: new Set(['m']) } } as never);
    expect(panelDisplayScope(store.getState() as never, {}, 'A').read_ids).toEqual([a]);
    store.setState({ filteredReadIds: { A: new Set([b]) } } as never);
    expect(panelDisplayScope(store.getState() as never, {}, 'A').read_ids).toEqual([]);
  });
});

describe('r4 #7 a fit over several panels holds only reads some panel shows', () => {
  it('an unrestricted copy hiding x and a copy showing only b: x is left out', async () => {
    const { datasetDisplayScopes, unionScope } = await import('./panelDisplayScope');
    store.setState({ panels: [panel('p1', 'A'), panel('p2', 'A', { stateKey: 'A:copy' })],
      filteredReadIds: { 'A:copy': new Set(['b']) } } as never);
    const out = datasetDisplayScopes(store.getState() as never, { A: new Set(['x']) }, { A: ['A', 'A:copy'] });
    expect(out.readIds.A).toBeUndefined();
    expect(out.excludeReadIds.A).toEqual(['x']);
    // Two restricted destinations: each one's hidden reads go before the union.
    expect(unionScope([{ read_ids: ['a', 'h'], exclude_read_ids: ['h'] }, { read_ids: ['b'] }])).toEqual({ read_ids: ['a', 'b'], exclude_read_ids: ['h'] });
  });
});

describe('r4 #9 feature pattern groups are numbered on the reads the panels show', () => {
  it('a hidden read\'s pattern takes no group number', async () => {
    const { statesOfShownReads, patternGroups } = await import('./featureClustering');
    store.setState({ panels: [panel('p1', 'A')] } as never);
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['a']) } });
    const feats = [{ kind: 'nfr-variant', source: 'j', id: 'X', dataset_id: null, datasets: ['A'], label: 'X', span: null, members: {}, evaluated: {} },
      { kind: 'nfr-variant', source: 'j', id: 'Y', dataset_id: null, datasets: ['A'], label: 'Y', span: null, members: {}, evaluated: {} }];
    const states = { features: feats, by_dataset: { A: { a: '00', b: '11', c: '10', e: '01' } } };
    const refs = feats.map(f => ({ kind: f.kind, source: f.source, id: f.id })) as never;
    const shown = statesOfShownReads(states as never, { A: ['A'] });
    expect(Object.keys(shown.by_dataset.A).sort()).toEqual(['b', 'c', 'e']);
    expect(patternGroups(shown, refs).byDataset.A.b).toBe(2);
    useReadActionsStore.setState({ excludedReadIds: {} });
  });
});

describe('r4 #22 a resent identical notebook filter does not stop a run', () => {
  it('the population compares the filter by content', async () => {
    const { beginProgressiveAnalysis, cancelProgressiveAnalysis } = await import('./progressiveAnalysis');
    const { useBrowserStore } = await import('../stores/browserStore');
    const baseline = useBrowserStore.getState();
    useBrowserStore.setState({ chrom: 'chr1', start: 100, end: 200, activeClusterTreeNodeId: null,
      panels: [{ id: 'p', datasetId: 'ds', stateKey: 'ds', contentType: 'dataset' } as never], clusterAssignments: {},
      readSortOrder: {}, clusterOrder: {}, clusterFocus: {}, filteredReadIds: {}, selectedClusters: {}, jupyterReadOrder: {},
      jupyterReadFilter: { ds: ['a', 'b'] } });
    try {
      const run = beginProgressiveAnalysis('sort', ['ds']); run.refine();
      useBrowserStore.setState({ jupyterReadFilter: { ds: ['a', 'b'] } });
      expect(run.current()).toBe(true);
      useBrowserStore.setState({ jupyterReadFilter: { ds: ['a'] } });
      expect(run.current()).toBe(false);
      run.dispose();
    } finally {
      cancelProgressiveAnalysis();
      useBrowserStore.setState(baseline);
    }
  });
});

describe('Codex round 5 regressions of dfdbf0f20', () => {
  const aid = (q: string, rec = 'r:0', row = 0, placement = 'primary') => `lift-cohort:v1 ${JSON.stringify([`lib|${q}`, q, rec, row, placement])}`;
  it('a record-keyed label of a shown placement stays in scope', async () => {
    const { assignmentsInScope } = await import('./panelDisplayScope');
    const { recordKey } = await import('./recordKeys');
    const a = aid('m');
    const rk = recordKey(a)!;
    expect(assignmentsInScope({ [rk]: 3 }, { read_ids: [a] })).toEqual({ [rk]: 3 });
  });
  it('a selected sibling placement outside the focus is not sent', async () => {
    const { clusterWindows } = await import('./clusterTargets');
    const a = aid('m', 'r:0', 0), b = aid('m', 'r:0', 1);
    store.setState({ panels: [panel('p1', 'A')], clusterAssignments: { A: { [a]: 0, [b]: 1 } }, clusterFocus: { A: new Set([0]) },
      selectedClusters: { A: new Set([1]) }, filteredReadIds: { A: new Set(['m']) } } as never);
    expect(clusterWindows(store.getState() as never, ['A']).find(w => w.result_key === 'A')!.read_ids).toEqual([]);
  });
  it('a union keeps a hidden segment out when a kept read name would admit it', async () => {
    const { unionScope } = await import('./panelDisplayScope');
    expect(unionScope([{ read_ids: ['m'], exclude_read_ids: ['m_1'] }])).toEqual({ read_ids: ['m'], exclude_read_ids: ['m_1'] });
  });
  it('an untargeted dataset\'s states never number the groups', async () => {
    const { statesOfShownReads } = await import('./featureClustering');
    store.setState({ panels: [panel('p1', 'A'), panel('p2', 'B')] } as never);
    const out = statesOfShownReads({ features: [], by_dataset: { A: { a: '1' }, B: { b: '0' } } } as never, { A: ['A'] });
    expect(out.by_dataset).toEqual({ A: { a: '1' } });
  });
});
