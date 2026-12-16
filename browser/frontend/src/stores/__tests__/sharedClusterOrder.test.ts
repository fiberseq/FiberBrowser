/**
 * Cluster order is one shared rule across every open panel (user report against 3.1.3: "the clusters are not staying
 * in a consistent sort order between multiple open samples"). Each case below was a separate cause of panels showing
 * the same clusters in different orders; each fails without the shared order.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import { createTestStore } from './helpers';
import { carryPreviewClusterState } from '../../utils/clusterLabelMatch';
import { deserializeSavedState, serializeState } from '../historySlice';
import { chainsConsistent, sharedSortOrders } from '../sharedClusterOrder';
const await_import = () => ({ chainsConsistent });
import { mergeScopedSortOrder } from '../../utils/sortScope';
import type { BrowserState } from '../browserStore';

let store: ReturnType<typeof createTestStore>;
/** One fit labels both panels (a Cluster run over both samples). */
const FIT = { labelSpace: 'fit:1' };

const assign = (prefix: string, sizes: number[]) => {
  const out: Record<string, number> = {};
  sizes.forEach((n, cluster) => { for (let i = 0; i < n; i++) out[`${prefix}${cluster}_${i}`] = cluster; });
  return out;
};

/** Each panel's order, limited to the clusters it holds (what its read track draws). */
const shown = (key: string) => {
  const s = store.getState();
  const present = new Set(Object.values(s.clusterAssignments[key] ?? {}));
  return (s.clusterOrder[key] ?? []).filter(c => present.has(c));
};
/** Whether two panels draw their shared clusters in the same relative order. */
const sameRelativeOrder = (a: string, b: string) => {
  const ob = new Set(shown(b));
  const oa = new Set(shown(a));
  return JSON.stringify(shown(a).filter(c => ob.has(c))) === JSON.stringify(shown(b).filter(c => oa.has(c)));
};

beforeEach(() => {
  localStorage.clear();
  store = createTestStore();
  store.setState({
    panels: [
      { id: 'pa', contentType: 'dataset', datasetId: 'A', subTracks: [], collapsed: false, linkGroup: null },
      { id: 'pb', contentType: 'dataset', datasetId: 'B', subTracks: [], collapsed: false, linkGroup: null },
    ] as never,
  });
});

describe('one cluster order for every panel', () => {
  it('a panel clustered after another was sorted takes the shared order, not ascending ids (re-cluster, new sample)', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), FIT);
    store.getState().setClusterOrder('A', [2, 0, 1]);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), FIT);
    expect(shown('B')).toEqual([2, 0, 1]);
  });

  it('reordering clusters in one panel reorders them in every panel (read-track drag, Overview drag)', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5, 5]), FIT);
    store.getState().setClusterOrder('A', [3, 1, 0, 2]);
    expect(shown('B')).toEqual([3, 1, 0, 2]);
  });

  it('a cluster one panel lacks keeps its shared place when it appears there (dynamic reassignment, pan)', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 0, 5]), FIT);
    store.getState().setClusterOrder('A', [3, 2, 1, 0]);
    expect(sameRelativeOrder('A', 'B')).toBe(true);
    // Cluster 2 now appears in B (a viewport move reassigns its reads).
    store.getState().setClusterAssignments('B', { ...assign('b', [5, 5, 0, 5]), b2_0: 2 }, { merge: true });
    expect(shown('B')).toEqual([3, 2, 1, 0]);
  });

  it('a sorted order for one panel that lacks a cluster keeps the others\' cluster after the one it followed', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 0, 5, 5]), FIT);
    store.getState().setClusterOrder('A', [3, 1, 2, 0]);
    store.getState().setClusterOrder('B', [0, 2, 3]);
    // (B's order leads; A's own steps are kept where they don't contradict it: 1 still follows 3.)
    expect(shown('A')).toEqual([0, 2, 3, 1]);
    expect(shown('B')).toEqual([0, 2, 3]);
  });

  it('an SV allele split keeps its own order (its groups are not clusters)', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), { svSplit: true, labelSpace: 'fit:1' } as never);
    store.setState(s => ({ svSplits: { ...(s.svSplits ?? {}), B: { svId: 'x' } as never } }));
    store.getState().setClusterOrder('B', [0, 1, 2]);
    store.getState().setClusterOrder('A', [2, 1, 0]);
    expect(shown('B')).toEqual([0, 1, 2]);
  });

  it('per-panel order stays available as a parameter', () => {
    store.getState().setClusterOrderScope('per-panel');
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), FIT);
    store.getState().setClusterOrder('A', [2, 0, 1]);
    expect(shown('B')).toEqual([0, 1, 2]);
    // Back to shared: the panels line up again, on the first panel's order.
    store.getState().setClusterOrderScope('shared');
    expect(shown('B')).toEqual([2, 0, 1]);
  });

  it('a restored or undone state with diverging orders is lined up on the first panel', () => {
    store.setState({
      clusterAssignments: { A: assign('a', [5, 5, 5]), B: assign('b', [5, 5, 5]) },
      clusterOrder: { A: [1, 2, 0], B: [0, 1, 2] },
    });
    expect(shown('A')).toEqual([1, 2, 0]);
    expect(shown('B')).toEqual([1, 2, 0]);
  });

  it('a panel with a cluster the first lacks keeps it after the one it followed (the headless engine draws the same: test_shared_cluster_order.py)', () => {
    store.setState({
      clusterAssignments: { A: assign('a', [5, 5, 5]), B: assign('b', [5, 5, 5, 5]) },
      clusterOrder: { A: [2, 0, 1], B: [0, 1, 3, 2] },
    });
    expect(shown('B')).toEqual([2, 0, 1, 3]);
  });
});

describe('panels fitted separately', () => {
  it('keep their own orders: cluster numbers of two fits are not the same clusters', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), { labelSpace: 'fit:1' });
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), { labelSpace: 'fit:2' });
    store.getState().setClusterOrder('A', [2, 0, 1]);
    expect(shown('B')).toEqual([0, 1, 2]);
  });

  it('a panel labelled for the first time without a fit is a fit of its own; a merge keeps the panel\'s fit', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]));
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]));
    expect(store.getState().clusterLabelSpace.A).not.toBe(store.getState().clusterLabelSpace.B);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), { labelSpace: 'fit:9' });
    store.getState().setClusterAssignments('B', { b0_0: 1 }, { merge: true });
    expect(store.getState().clusterLabelSpace.B).toBe('fit:9');
  });

  it('a state from before 3.1.4 (no recorded fits) is one shared space', () => {
    store.setState({
      clusterAssignments: { A: assign('a', [5, 5, 5]), B: assign('b', [5, 5, 5]) },
      clusterOrder: { A: [1, 2, 0] },
      clusterLabelSpace: {},
    });
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]));
    expect(shown('B')).toEqual([1, 2, 0]);
  });
});

describe('a refit after a preview', () => {
  it('moves every panel\'s order by one pooled preview-to-refit match', () => {
    // Pooled labels: the refit's 0 is the preview's 1 overall; panel B alone (few reads) would match otherwise.
    const preview = {
      A: { a1: 0, a2: 0, a3: 0, a4: 1, a5: 1, a6: 1, a7: 1, a8: 1, a9: 1 },
      B: { b1: 0, b2: 0, b3: 1 },
    };
    const refined = {
      A: { a1: 1, a2: 1, a3: 1, a4: 0, a5: 0, a6: 0, a7: 0, a8: 0, a9: 0 },
      B: { b1: 0, b2: 0, b3: 1 },
    };
    const out = carryPreviewClusterState({
      clusterOrder: { A: [0, 1], B: [0, 1] }, clusterFocus: {}, selectedClusters: {},
    }, ['A', 'B'], preview, refined);
    const order = { A: [0, 1], B: [0, 1], ...(out.clusterOrder ?? {}) };
    expect(order.A).toEqual(order.B);
  });
});

describe('sessions', () => {
  it('keep the order scope and each panel\'s fit; a session without them is shared, one space', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5]), { labelSpace: 'fit:1' });
    store.getState().setClusterAssignments('B', assign('b', [5, 5]), { labelSpace: 'fit:2' });
    store.getState().setClusterOrderScope('per-panel');
    const saved = JSON.parse(JSON.stringify(serializeState(store.getState() as unknown as BrowserState)));
    const back = deserializeSavedState(saved);
    expect(back.clusterOrderScope).toBe('per-panel');
    expect(back.clusterLabelSpace).toEqual({ A: 'fit:1', B: 'fit:2' });
    delete saved.clusterOrderScope; delete saved.clusterLabelSpace;
    const old = deserializeSavedState(saved);
    expect(old.clusterOrderScope).toBe('shared');
    expect(old.clusterLabelSpace).toEqual({});
  });
});

describe('Codex round 1 (each failed before its fix)', () => {
  it('#1 duplicating a panel keeps the original in its fit: a drag in the other sample still moves it', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [5, 5, 5]), FIT);
    store.getState().duplicatePanel('pa');
    store.getState().setClusterOrder('B', [2, 1, 0]);
    expect(shown('pa')).toEqual([2, 1, 0]);
  });

  it('#2 a joint subclustering of panels from two fits is one fit: one order', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5]), { labelSpace: 'fit:a' });
    store.getState().setClusterAssignments('B', assign('b', [5, 5]), { labelSpace: 'fit:b' });
    store.getState().captureActiveClusterTreeNode({ name: 'All reads' });
    store.getState().commitSubcluster({ A: { a0_0: 0, a0_1: 1 }, B: { b0_0: 0, b0_1: 1 } }, { sourceClusterIds: [0] });
    expect(store.getState().clusterLabelSpace.A).toBe(store.getState().clusterLabelSpace.B);
    store.getState().setClusterOrder('A', [1, 0, -1]);
    expect(sameRelativeOrder('A', 'B')).toBe(true);
  });

  it('#5 a merge across a fit\'s panels gives the merged pattern one number in all of them', () => {
    store.getState().setClusterAssignments('A', assign('a', [5, 5, 5]), FIT);
    store.getState().setClusterAssignments('B', { ...assign('b', [0, 5, 5]) }, FIT);
    store.getState().setClusterSelection('A', [0, 1, 2]);
    store.getState().setClusterSelection('B', [0, 1, 2]);
    store.getState().mergeSelectedClusters(['A', 'B']);
    const ids = (k: string) => [...new Set(Object.values(store.getState().clusterAssignments[k]))];
    expect(ids('A')).toEqual([0]);
    expect(ids('B')).toEqual([0]);
  });

  it('#17 panels that already agree are left as they are when only the panels change', () => {
    store.setState({ panels: [...store.getState().panels,
      { id: 'pc', contentType: 'dataset', datasetId: 'C', subTracks: [], collapsed: false, linkGroup: null }] as never });
    store.setState({
      clusterAssignments: { A: assign('a', [1, 1, 1]), B: { b0: 0, b2: 2, b3: 3 }, C: { c0: 0, c1: 1, c4: 4 } },
      clusterOrder: { A: [0, 1, 2], B: [0, 2, 3], C: [0, 1, 4] },
    });
    store.getState().setPanelCollapsed('pc', true);
    expect(store.getState().clusterOrder.B).toEqual([0, 2, 3]);
  });


  it('#9 a pooled scoped sort written panel by panel ends in the pooled order in both (not led back by the second)', () => {
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterAssignments('B', { b1: 1, b2: 2 }, FIT);
    store.setState({ clusterOrder: { A: [0, 1, 2], B: [0, 1, 2] } });
    const pooled = [1, 0, 2];
    const answers = [{ stateKey: 'A', scoped: true, own: [1, 0] }, { stateKey: 'B', scoped: true, own: [1, 2] }];
    const now = store.getState();
    const finalFor = sharedSortOrders(now, answers);
    for (const a of answers) store.getState().setClusterOrder(a.stateKey, finalFor(a.stateKey, pooled, true));
    expect(shown('A')).toEqual([1, 0]);
    expect(shown('B')).toEqual([1, 2]);
    // (Each panel merging its own scoped answer into its old order, as before the fix, ends in the old order.)
    const old = createTestStore();
    old.setState({ panels: now.panels, clusterAssignments: now.clusterAssignments, clusterLabelSpace: now.clusterLabelSpace,
      clusterOrder: { A: [0, 1, 2], B: [0, 1, 2] } } as never);
    for (const a of answers) old.getState().setClusterOrder(a.stateKey, mergeScopedSortOrder([0, 1, 2], pooled.filter(c => a.own.includes(c)), true));
    expect(old.getState().clusterOrder.A.filter(c => c !== 2)).toEqual([0, 1]);
  });
});

describe('Codex round 2 (each failed before its fix)', () => {
  const addC = () => store.setState({ panels: [...store.getState().panels,
    { id: 'pc', contentType: 'dataset', datasetId: 'C', subTracks: [], collapsed: false, linkGroup: null }] as never });

  it('#8 a pooled sort of three sparse panels, written together, stays the pooled order in all three', () => {
    addC();
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterAssignments('B', { b1: 1, b2: 2 }, FIT);
    store.getState().setClusterAssignments('C', { c1: 1, c2: 2 }, FIT);
    store.setState({ clusterOrder: { A: [0, 1], B: [1, 2], C: [1, 2] } });
    const pooled = [2, 1, 0];
    const answers = [{ stateKey: 'A', scoped: false }, { stateKey: 'B', scoped: false }, { stateKey: 'C', scoped: false }];
    const finalFor = sharedSortOrders(store.getState(), answers);
    store.getState().setClusterOrders(Object.fromEntries(answers.map(a => [a.stateKey, finalFor(a.stateKey, pooled, false)])));
    expect(shown('A')).toEqual([1, 0]);
    expect(shown('B')).toEqual([2, 1]);
    expect(shown('C')).toEqual([2, 1]);
  });

  it('#10 orders that agree pairwise but form a cycle are lined up into one order', () => {
    addC();
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterAssignments('B', { b1: 1, b2: 2 }, FIT);
    store.getState().setClusterAssignments('C', { c0: 0, c2: 2 }, FIT);
    store.setState({ clusterOrder: { A: [0, 1], B: [1, 2], C: [0, 2] } });
    store.getState().setClusterOrder('C', [2, 0]);
    const s = store.getState();
    const pos = (k: string, c: number) => s.clusterOrder[k].indexOf(c);
    // C's drag leads: 2 before 0 everywhere, and no cycle (one order draws all three).
    expect(pos('C', 2)).toBeLessThan(pos('C', 0));
    const chains = ['A', 'B', 'C'].map(k => shown(k));
    const { chainsConsistent } = await_import();
    expect(chainsConsistent(chains)).toBe(true);
  });

  it('#10 re-applying the same labels never reorders a sparse panel from the others\' partial orders', () => {
    addC();
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1, a2: 2 }, FIT);
    store.getState().setClusterAssignments('B', { b1: 1, b2: 2 }, FIT);
    store.getState().setClusterAssignments('C', { c0: 0, c2: 2 }, FIT);
    store.setState({ clusterOrder: { A: [0, 1, 2], B: [1, 2], C: [0, 2] } });
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1, a2: 2 }, FIT);
    expect(store.getState().clusterOrder.A).toEqual([0, 1, 2]);
  });
});


describe('Codex round 2: the model and its fit', () => {
  it('#4 the model\'s fit and features are saved and restored with its centroids (history, branches)', () => {
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterCentroids({ 0: [1], 1: [0] }, [1]);
    store.setState({ clusterModelLabelSpace: 'fit:1', clusterModelSignature: 'sig-M' });
    const saved = deserializeSavedState(serializeState(store.getState() as BrowserState) as never);
    expect(saved.clusterModelLabelSpace).toBe('fit:1');
    expect(saved.clusterModelSignature).toBe('sig-M');
    store.getState().captureActiveClusterTreeNode({ name: 'All reads' });
    const node = store.getState().activeClusterTreeNodeId!;
    store.setState({ clusterModelLabelSpace: 'fit:Z', clusterModelSignature: 'sig-Z', clusterCentroids: { 0: [5] } });
    store.getState().applyClusterTreeNode(node);
    const s = store.getState();
    expect(s.clusterCentroids[0]).toEqual([1]);
    expect(s.clusterModelLabelSpace).toBe('fit:1');
    expect(s.clusterModelSignature).toBe('sig-M');
  });

  it('#3 dynamic reassignment labels only the model\'s panels and unclustered ones', async () => {
    const { modelReassignmentKeys } = await import('../sharedClusterOrder');
    const st = { clusterAssignments: { A: { a: 0 }, B: { b: 0 }, C: {} }, clusterLabelSpace: { A: 'fit:X', B: 'fit:Y' } };
    expect(modelReassignmentKeys({ a: ['A'], b: ['B'], c: ['C'] }, st, 'fit:Y')).toEqual({ b: ['B'], c: ['C'] });
  });
});

describe('Codex round 2 #7: merges', () => {
  const ids = (k: string) => [...new Set(Object.values(store.getState().clusterAssignments[k]))].sort();
  it('never folds a cluster a panel did not pick into the merged one', () => {
    store.getState().setClusterAssignments('A', assign('a', [3, 3, 3]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [3, 3, 3]), FIT);
    store.getState().setClusterSelection('A', [0, 1]);
    store.getState().setClusterSelection('B', [1, 2]);
    store.getState().mergeSelectedClusters(['A', 'B']);
    expect(ids('A')).toEqual([0, 1, 2]);
    expect(ids('B')).toEqual([0, 1, 2]);
  });
  it('one merge when the picked clusters are spread over sparse panels', () => {
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterAssignments('B', { b2: 2, b3: 3 }, FIT);
    store.getState().setClusterSelection('A', [0, 1, 2, 3]);
    store.getState().setClusterSelection('B', [0, 1, 2, 3]);
    store.getState().mergeSelectedClusters(['A', 'B']);
    expect(ids('A')).toEqual(ids('B'));
    expect(ids('A')).toHaveLength(1);
  });
});

describe('Codex round 3 (each failed before its fix)', () => {
  const addC = () => store.setState({ panels: [...store.getState().panels,
    { id: 'pc', contentType: 'dataset', datasetId: 'C', subTracks: [], collapsed: false, linkGroup: null }] as never });

  it('#1 a pooled sort of two of three sparse panels keeps the sorted order (the third follows)', () => {
    addC();
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().setClusterAssignments('B', { b1: 1, b2: 2 }, FIT);
    store.getState().setClusterAssignments('C', { c0: 0, c2: 2 }, FIT);
    store.setState({ clusterOrder: { A: [0, 1], B: [1, 2], C: [0, 2] } });
    store.getState().setClusterOrders({ A: [1, 0], B: [2, 1] });
    expect(shown('A')).toEqual([1, 0]);
    expect(shown('B')).toEqual([2, 1]);
    expect(shown('C')).toEqual([2, 0]);
  });

  it('#2 a cluster a panel gains on a pan never reverses another panel', () => {
    addC();
    store.getState().setClusterAssignments('A', { a1: 1, a2: 2 }, FIT);
    store.getState().setClusterAssignments('B', { b0: 0, b3: 3 }, FIT);
    store.getState().setClusterAssignments('C', { c0: 0, c1: 1 }, FIT);
    store.setState({ clusterOrder: { A: [1, 2], B: [0, 3], C: [0, 1] } });
    store.getState().setClusterAssignments('C', { c2: 2 }, { merge: true, mirror: false });
    expect(shown('A')).toEqual([1, 2]);
    expect(shown('B')).toEqual([0, 3]);
    expect(shown('C')).toEqual([0, 1, 2]);
  });
});

describe('Codex round 3: merges and the model', () => {
  const ids = (k: string) => [...new Set(Object.values(store.getState().clusterAssignments[k]))].sort();
  it('#7 a merge picked in one panel applies to every targeted panel of the fit, and is no longer a reference', () => {
    store.getState().setClusterAssignments('A', assign('a', [3, 3]), FIT);
    store.getState().setClusterAssignments('B', assign('b', [3, 3]), FIT);
    store.setState({ clusterModelLabelSpace: 'fit:1', clusterModelSignature: 'sig' });
    store.getState().setClusterSelection('A', [0, 1]);
    store.getState().mergeSelectedClusters(['A', 'B']);
    expect(ids('A')).toEqual([0]);
    expect(ids('B')).toEqual([0]);
    expect(store.getState().clusterModelSignature).toBeNull();
  });
  it('#6 the model\'s fit is mirrored into the active branch', () => {
    store.getState().setClusterAssignments('A', { a0: 0, a1: 1 }, FIT);
    store.getState().captureActiveClusterTreeNode({ name: 'All reads' });
    store.getState().setClusterModelIdentity('fit:child', 'sig-child');
    const node = store.getState().clusterTreeNodes[store.getState().activeClusterTreeNodeId!];
    expect(node.modelLabelSpace).toBe('fit:child');
    expect(node.modelSignature).toBe('sig-child');
  });
});

describe('Codex round 3 #18', () => {
  it('duplicating a panel keeps the original\'s hidden reads hidden', async () => {
    const { useReadActionsStore } = await import('../readActionsStore');
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r1']) } });
    store.getState().duplicatePanel('pa');
    const src = store.getState().panels.find((p: { id: string }) => p.id === 'pa') as { stateKey?: string };
    expect(useReadActionsStore.getState().excludedReadIds[src.stateKey!]?.has('r1')).toBe(true);
  });
});
