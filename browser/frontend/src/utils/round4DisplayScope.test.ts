/**
 * Codex round 3 open items (#8, #10, #11, #12, #19): every analysis uses exactly the reads each panel displays.
 * Written before the fixes; each failed on 24b667f21 (the merge of fix/fb-314 96ed227a8).
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { createTestStore } from '../stores/__tests__/helpers';
import { useBrowserStore, type BrowserState } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { clusterWindows } from './clusterTargets';
import { comparisonPanelScope } from '../utils/haplotypeComparison';
import { idSetHas } from './recordKeys';
import { displayedSortScope } from './sortScope';
import { scopedClusters } from '../components/controls/cluster-detail/clusterChartScope';
import { beginProgressiveAnalysis, cancelProgressiveAnalysis } from './progressiveAnalysis';

let store: ReturnType<typeof createTestStore>;
const panel = (id: string, datasetId: string, extra: Record<string, unknown> = {}) =>
  ({ id, contentType: 'dataset', datasetId, stateKey: datasetId, subTracks: [], collapsed: false, ...extra });
beforeEach(() => {
  localStorage.clear();
  store = createTestStore();
  store.setState({ chrom: 'chr1', start: 100, end: 900, currentGenome: 'test', selectedDatasets: new Set(),
    datasets: [{ id: 'A', label: 'A' }, { id: 'B', label: 'B' }], selectedPeaks: new Set(), selectedFeatures: [],
    panels: [panel('pa', 'A'), panel('pb', 'B')], clusterPeakMode: 'nuc', clusterFeatureRules: [], filteredReadIds: {},
    clusterAssignments: { A: { a0: 0, a1: 1, a2: 2 }, B: { b0: 0, b1: 1 } }, clusterFocus: {}, selectedClusters: {},
    jupyterReadFilter: {}, clusterTreeNodes: {}, activeClusterTreeNodeId: null } as never);
  useReadActionsStore.setState({ excludedReadIds: {} });
  useSplitPanelStore.setState({ reads: {} } as never);
});

describe('#8 toolbar clustering scopes each window to the panel\'s displayed reads', () => {
  it('a notebook read filter limits the window', () => {
    store.setState({ jupyterReadFilter: { A: ['a0', 'a2'] } } as never);
    const w = clusterWindows(store.getState() as BrowserState, ['A', 'B']);
    expect(w.find(x => x.result_key === 'A')!.read_ids?.sort()).toEqual(['a0', 'a2']);
    expect(w.find(x => x.result_key === 'B')!.read_ids).toBeUndefined();
  });
  it('a child branch limits the windows of the panels it was computed for', () => {
    store.setState({ clusterTreeNodes: { root: { id: 'root', parentId: null, assignments: {} },
      child: { id: 'child', parentId: 'root', assignments: { A: { a0: 0, a1: 1 } } } },
      activeClusterTreeNodeId: 'child', clusterAssignments: { A: { a0: 0, a1: 1 }, B: { b0: 0, b1: 1 } } } as never);
    const w = clusterWindows(store.getState() as BrowserState, ['A', 'B']);
    expect(w.find(x => x.result_key === 'A')!.read_ids?.sort()).toEqual(['a0', 'a1']);
    expect(w.find(x => x.result_key === 'B')!.read_ids).toBeUndefined();
  });
  it('picked clusters narrow the focus; they never replace it', () => {
    store.setState({ clusterFocus: { A: new Set([0, 1]) }, selectedClusters: { A: new Set([1, 2]) } } as never);
    const w = clusterWindows(store.getState() as BrowserState, ['A']);
    expect(w[0].read_ids).toEqual(['a1']);
  });
});

describe('#11 comparison clustering scopes a panel with its split and its branch', () => {
  it('a split panel\'s own reads and a child branch\'s reads', () => {
    store.setState({ panels: [panel('pa', 'A', { stateKey: 'A:s', readSubset: { rule: { kind: 'sv' }, at: { chrom: 'chr1', start: 100, end: 900 } } })],
      clusterAssignments: { 'A:s': { a0: 0, a1: 1, a2: 2 } } } as never);
    useSplitPanelStore.setState({ reads: { 'A:s': { state: 'ready', ids: new Set(['a0', 'a1']) } } } as never);
    expect(comparisonPanelScope(store.getState() as never, {}, 'A:s', 'A').read_ids?.sort()).toEqual(['a0', 'a1']);
    store.setState({ panels: [panel('pa', 'A')], clusterAssignments: { A: { a0: 0, a2: 2 } },
      clusterTreeNodes: { root: { id: 'root', parentId: null }, child: { id: 'child', parentId: 'root', assignments: { A: {} } } },
      activeClusterTreeNodeId: 'child' } as never);
    expect(comparisonPanelScope(store.getState() as never, {}, 'A', 'A').read_ids?.sort()).toEqual(['a0', 'a2']);
  });
});

describe('#12 a native segment name matches its read, as the read track matches it', () => {
  it('m_1 is shown under a filter naming m (and m under m_1)', () => {
    expect(idSetHas(new Set(['m']), ['m_1'], null)).toBe(true);
    expect(idSetHas(new Set(['m_1']), ['m'], null)).toBe(true);
    expect(displayedSortScope(['m_1'], ['m'], undefined)).toEqual(['m_1']);
  });
});

describe('#10 Overview clusters: every panel\'s order, displayed reads, each panel\'s own focus', () => {
  it('a cluster only B shows takes the place B gives it', () => {
    const s = { clusterAssignments: { A: { a: 2, b: 0 }, B: { c: 2, d: 1, e: 0 } }, clusterOrder: { A: [2, 0], B: [2, 1, 0] },
      clusterFocus: {}, selectedClusters: {} };
    expect(scopedClusters(['A', 'B'], s).clusters.map(c => c.cluster)).toEqual([2, 1, 0]);
  });
  it('counts only the reads each panel shows; a focus in A does not hide B\'s clusters', () => {
    const s = { clusterAssignments: { A: { a: 0, b: 0, c: 1 }, B: { d: 0, e: 1 } }, clusterOrder: { A: [0, 1], B: [0, 1] },
      clusterFocus: { A: new Set([0]) }, selectedClusters: {} };
    const out = scopedClusters(['A', 'B'], s, { A: { exclude_read_ids: ['b'] }, B: {} });
    expect(out.clusters.find(c => c.cluster === 0)!.counts).toEqual([1, 1]);
    expect(out.visible.map(c => c.cluster)).toEqual([0, 1]);
  });
});

describe('#19 a sort or fit is not applied after its population changes', () => {
  const baseline = useBrowserStore.getState();
  beforeEach(() => useBrowserStore.setState({ ...baseline, chrom: 'chr1', start: 100, end: 200,
    panels: [{ id: 'p', datasetId: 'ds', stateKey: 'ds', contentType: 'dataset' } as never],
    activeClusterTreeNodeId: null, clusterAssignments: {}, readSortOrder: {}, clusterOrder: {},
    clusterFocus: {}, filteredReadIds: {}, selectedClusters: {}, jupyterReadOrder: {}, jupyterReadFilter: {} }));
  afterEach(() => { cancelProgressiveAnalysis(); useBrowserStore.setState(baseline); useReadActionsStore.setState({ excludedReadIds: {} }); });
  it('hiding a read stops it', () => {
    const run = beginProgressiveAnalysis('sort', ['ds']); run.refine();
    useReadActionsStore.setState({ excludedReadIds: { ds: new Set(['r1']) } });
    expect(run.current()).toBe(false);
    run.dispose();
  });
  it('a notebook read filter stops it', () => {
    const run = beginProgressiveAnalysis('sort', ['ds']); run.refine();
    useBrowserStore.setState({ jupyterReadFilter: { ds: ['r1'] } });
    expect(run.current()).toBe(false);
    run.dispose();
  });
  it('a change of the read policy (Max gap) stops it', () => {
    const run = beginProgressiveAnalysis('sort', ['ds']); run.refine();
    useBrowserStore.setState({ terminalGapThreshold: 1234 } as never);
    expect(run.current()).toBe(false);
    run.dispose();
  });
});

describe('#10 Merge similar clusters pools one fit only', () => {
  it('panels of another fit are not sent with the first one\'s', async () => {
    const { clusterMergeInputs } = await import('../components/controls/cluster-detail/clusterChartScope');
    store.setState({ clusterLabelSpace: { A: 'fit:1', B: 'fit:2' } } as never);
    const inputs = clusterMergeInputs(store.getState() as never, ['A', 'B'], { A: 'A', B: 'B' });
    expect(inputs.rounds.flatMap(r => Object.values(r.keyByDataset))).toEqual(['A']);
  });
});

describe('#16 a live figure draws the notebook read filter the tab shows', () => {
  it('the live push carries it, and a change of it pushes again', async () => {
    const { liveOnlyFigureFields, LIVE_FIGURE_WATCHED_KEYS } = await import('../hooks/useLiveFigureState');
    expect(liveOnlyFigureFields({ jupyterReadFilter: { A: ['a0'] } } as never)).toMatchObject({ jupyterReadFilter: { A: ['a0'] } });
    expect(LIVE_FIGURE_WATCHED_KEYS as readonly string[]).toContain('jupyterReadFilter');
  });
});

describe('#21 a repeated toolbar sort takes over from a dataset\'s notebook order in a copy', () => {
  it('a copy drawing its dataset\'s notebook order is not a no-op', async () => {
    const { drawsNotebookOrder } = await import('./sortScope');
    const s = { panels: [panel('pa', 'A', { stateKey: 'A:copy' })], jupyterReadOrder: { A: ['a2', 'a1'] } };
    expect(drawsNotebookOrder(s as never, 'A:copy')).toBe(true);
    expect(drawsNotebookOrder({ ...s, jupyterReadOrder: { A: ['a2'], 'A:copy': [] } } as never, 'A:copy')).toBe(false);
  });
});

describe('#9 a dataset-level fit (Cluster by annotations) is of the reads its panels show', () => {
  it('the union of the panels\' shown reads, and the reads hidden in all of them', async () => {
    const { datasetDisplayScopes } = await import('./panelDisplayScope');
    const st = {
      panels: [panel('pa', 'A'), panel('pc', 'A', { stateKey: 'A:copy' })],
      filteredReadIds: { A: new Set(['a1', 'a2']), 'A:copy': new Set(['a3']) },
    };
    const out = datasetDisplayScopes(st as never, { A: new Set(['a2', 'a9']), 'A:copy': new Set(['a9']) }, { A: ['A', 'A:copy'] });
    expect(out.readIds.A).toEqual(['a1', 'a3']);
    // (And the reads hidden where no panel shows them.)
    expect(out.excludeReadIds.A).toEqual(['a2', 'a9']);
  });
});

describe('#5 a pan reassignment labels only the panels the fit numbered, within the reads they show', () => {
  it('windows of the fit\'s panels only, without the focus, with their hidden reads', async () => {
    const { dynamicReassignWindows, dynamicResultKeys } = await import('./clusterTargets');
    const st = { ...store.getState(),
      panels: [panel('pa', 'A'), panel('pc', 'A', { stateKey: 'A:copy' }), panel('pb', 'B')],
      filteredReadIds: { A: new Set(['a1', 'a2']) }, clusterFocus: { A: new Set([0]) },
      clusterAssignments: { A: { a1: 0, a2: 1 } } };
    const ws = dynamicReassignWindows(st as never, { A: new Set(['a2']) }, ['A', 'B'], new Set(['A', 'B']));
    expect(ws.map(w => w.result_key).sort()).toEqual(['A', 'B']);
    const a = ws.find(w => w.result_key === 'A')!;
    expect(a.read_ids).toEqual(['a1', 'a2']);
    expect(a.exclude_read_ids).toEqual(['a2']);
    expect(dynamicResultKeys('A', { A: ['A', 'A:copy'] }, new Set(['A']))).toEqual(['A']);
    expect(dynamicResultKeys('ds', { ds: ['A', 'A:copy'] }, new Set(['A']))).toEqual(['A']);
  });
});

describe('#9/#12 dataset results and the projection map hold each panel\'s shown reads', () => {
  it('a copy takes only its own reads\' labels from a dataset-level result', async () => {
    const { perPanelAssignments } = await import('./panelDisplayScope');
    const st = { panels: [panel('pa', 'A'), panel('pc', 'A', { stateKey: 'A:copy' })], filteredReadIds: { 'A:copy': new Set(['a3']) } };
    const out = perPanelAssignments(st as never, { A: new Set(['a2']) }, { A: ['A', 'A:copy'] }, () => ({ a1: 0, a2: 1, a3: 0 }));
    expect(out).toEqual({ A: { a1: 0, a3: 0 }, 'A:copy': { a3: 0 } });
  });
  it('the projection map: the split\'s reads and focus, without hidden reads; never only the selected clusters', async () => {
    const { projectionMapAssignments } = await import('./panelDisplayScope');
    const st = { panels: [panel('pa', 'A')], filteredReadIds: {}, clusterFocus: { A: new Set([0, 1]) },
      selectedClusters: { A: new Set([0]) }, clusterAssignments: { A: { a1: 0, a2: 1, a3: 2, a4: 0 } } };
    const out = projectionMapAssignments(st as never, { A: new Set(['a4']) }, { A: 'A' }, { A: { a1: 0, a2: 1, a3: 2, a4: 0 } });
    expect(out).toEqual({ A: { a1: 0, a2: 1 } });
  });
});
