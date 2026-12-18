/**
 * 3.1.5 (sort with hidden clusters was slow): a sort only reorders reads already labelled. Writing a sort's result
 * (cluster order, read order, the notebook order it takes over from, the Sort selection, the undo step) must leave
 * the refill pass current: no new /api/assign_to_clusters pass, no stale-refill restore, the same pass identity.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { seedHistoryBaseline } from '../../stores/historySlice';
import { refillJobs, refillRequestKey, staleRefills, type QualityGate } from './useClusterRefill';

const gate: QualityGate = { revision: 0, ready: true };

function seed(focus: number[] | null, refill: boolean) {
  const st = useBrowserStore.getState();
  useBrowserStore.setState({
    chrom: 'chr1', start: 1000, end: 5000, clusterRefill: refill, clusterRefillMaxDistance: 0.5,
    clusterPatterns: {}, clusterCentroids: { 0: [0, 1], 1: [1, 0], 2: [0.5, 0.5] }, clusterPeakWidths: [2],
    clusterPeakRegions: [{ start: 2000, end: 2020, mode: 'accessibility' }],
    clusterAssignments: {}, clusterOrder: {}, clusterLabelSpace: {}, clusterFocus: {}, clusterRefillInfo: {},
    activeClusterTreeNodeId: null, clusterTreeNodes: {}, filteredReadIds: {}, readSortOrder: {}, jupyterReadOrder: {},
    clusterModelLabelSpace: 'fit:1', clusterModelSignature: 'sig', clusterModelFitKeys: null, clusterFeatureRules: [],
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }], analysisSampleSeed: 'seed',
  } as any);
  // The fit's labels, then (refill on, clusters hidden) the pass's labels over the whole working set.
  const fit = { a: 0, b: 1, c: 2, d: 0 };
  st.setClusterAssignments('A', fit, { mirror: false, labelSpace: 'fit:1' });
  st.setClusterOrder('A', [0, 1, 2]);
  if (focus) useBrowserStore.setState({ clusterFocus: { A: new Set(focus) } } as any);
  const requestKey = refillRequestKey(useBrowserStore.getState() as any, 'A', {}, gate);
  if (refill && focus && requestKey) {
    st.setClusterAssignments('A', { ...fit, e: 0, f: 1, g: 0, h: 2 }, { mirror: false, labelSpace: 'fit:1' });
    const written = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefillInfo: { A: { requestKey, total: 8, counts: { 0: 4, 1: 2, 2: 2 }, added: 4,
      base: fit, written, labelSpace: 'fit:1' } } } as any);
  }
  return requestKey;
}

/** What Browser.tsx's handleSort commits for a panel (progressive.commit). */
function commitSort(order: number[], reads: string[], selection: string) {
  seedHistoryBaseline(useBrowserStore.getState(), 'Before sorting', 'sorting');
  useBrowserStore.getState().setClusterOrders({ A: order });
  useBrowserStore.getState().setReadSortOrder('A', reads);
  useBrowserStore.setState(s => ({ jupyterReadOrder: { ...s.jupyterReadOrder, A: [] } }));
  useBrowserStore.setState({ sortSelection: selection } as any);
  useBrowserStore.getState().pushSnapshot(`Sort by ${selection}`);
}

describe('a sort does not start a refill pass', () => {
  beforeEach(() => { useBrowserStore.setState({ _historyStack: [], _historyPointer: -1 } as any); });

  it.each([
    ['one cluster focused, refill on', [0], true],
    ['one cluster focused, refill off', [0], false],
    ['several shown, one hidden, refill on', [0, 1], true],
    ['nothing hidden', null, true],
  ] as const)('%s: every sort mode keeps the pass current', (_label, focus, refill) => {
    const key = seed(focus ? [...focus] : null, refill);
    const before = useBrowserStore.getState();
    const assignments = before.clusterAssignments.A;
    const info = before.clusterRefillInfo.A;
    // A refilled panel holds a current pass (its labels are the pass's); the others have none to keep.
    expect(!!key && !!info).toBe(refill && !!focus);
    if (info) expect(Object.keys(assignments)).toHaveLength(8);
    expect(refillJobs(before as any, {}, gate)).toEqual([]);
    for (const [selection, order, reads] of [
      ['occupancy@nuc', [1, 0, 2], ['f', 'b', 'a', 'd', 'e', 'g', 'c', 'h']],
      ['occupancy@fire', [0, 2, 1], ['g', 'e', 'd', 'a', 'h', 'c', 'b', 'f']],
      ['similarity', [2, 1, 0], ['g', 'e', 'd', 'a', 'h', 'c', 'b', 'f']],
      ['projection', [0, 1, 2], ['a', 'd', 'e', 'g', 'b', 'f', 'c', 'h']],
    ] as const) {
      commitSort([...order], [...reads], selection);
      const s = useBrowserStore.getState() as any;
      expect(s.readSortOrder.A).toEqual(reads);
      // The labels are untouched, the pass's identity is the same and nothing asks for a pass or a restore.
      expect(s.clusterAssignments.A).toBe(assignments);
      expect(s.clusterRefillInfo.A).toBe(info);
      expect(refillRequestKey(s, 'A', {}, gate)).toBe(key);
      expect(refillJobs(s, {}, gate)).toEqual([]);
      expect(staleRefills(s, {}, gate)).toEqual([]);
    }
  });
});

describe('a sort clicked while a refill pass is pending waits for it', () => {
  it('reports the pending panels, and resolves when the pass lands, is stopped or times out', async () => {
    const { refillPendingKeys, waitForRefill } = await import('./awaitRefill');
    // Hidden clusters, refill on, no pass yet: pending.
    seed([0], false);
    useBrowserStore.setState({ clusterRefill: true } as any);
    const s = useBrowserStore.getState() as any;
    expect(refillPendingKeys(s, ['A'], {}, 0)).toEqual(['A']);
    // Refill off, or nothing hidden: nothing to wait for.
    expect(refillPendingKeys({ ...s, clusterRefill: false }, ['A'], {}, 0)).toEqual([]);
    expect(refillPendingKeys({ ...s, clusterFocus: {} }, ['A'], {}, 0)).toEqual([]);
    expect(await waitForRefill(['A'], () => false, 50)).toBe('timeout');
    expect(await waitForRefill(['A'], () => true, 5_000)).toBe('stopped');
    // The pass lands (its labels written and recorded): the wait ends.
    const waiting = waitForRefill(['A'], () => false, 5_000);
    const requestKey = refillRequestKey(useBrowserStore.getState() as any, 'A', {}, { revision: 0, ready: true })!;
    useBrowserStore.getState().setClusterAssignments('A', { a: 0, b: 1, c: 2, d: 0, e: 0 }, { mirror: false, labelSpace: 'fit:1' });
    const written = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefillInfo: { A: { requestKey, total: 5, counts: {}, added: 1, base: { a: 0, b: 1, c: 2, d: 0 },
      written, labelSpace: 'fit:1' } } } as any);
    expect(await waiting).toBe('landed');
    expect(refillPendingKeys(useBrowserStore.getState() as any, ['A'], {}, 0)).toEqual([]);
    // A current pass: no wait at all.
    expect(await waitForRefill(['A'], () => false, 5_000)).toBe('landed');
  });
});

describe('a full sort after its preview orders every read it sorted', () => {
  it('ranks reads new to the order where the sort puts them; others keep their places', async () => {
    const { mergeScopedReadOrder, mergeScopedSortOrder } = await import('../../utils/sortScope');
    // Preview of the displayed reads [d, a]; the full sort (after the pass labelled e) answers [e, d, a].
    expect(mergeScopedReadOrder(['d', 'a'], ['e', 'd', 'a'], true)).toEqual(['e', 'd', 'a']);
    // (The cluster-order merge appends new ids: the read order must not.)
    expect(mergeScopedSortOrder(['d', 'a'], ['e', 'd', 'a'], true)).toEqual(['d', 'a', 'e']);
    // Reads outside the sort keep their slots.
    expect(mergeScopedReadOrder(['x', 'd', 'y', 'a'], ['e', 'd', 'a'], true)).toEqual(['x', 'e', 'y', 'd', 'a']);
    expect(mergeScopedReadOrder(['a', 'b', 'c', 'd'], ['c', 'b'], true)).toEqual(['a', 'c', 'b', 'd']);
    expect(mergeScopedReadOrder(['a', 'b'], ['b', 'a'], false)).toEqual(['b', 'a']);
    expect(mergeScopedReadOrder([], ['b', 'a'], true)).toEqual(['b', 'a']);
  });
});

describe('a sort that waited for a pass checks what it was asked with', () => {
  it('goes on after the pass alone; stops after Undo, a move, a filter or a selection change', async () => {
    const { sortWaitInvalidated } = await import('./awaitRefill');
    seed([0], true);
    const asked = useBrowserStore.getState() as any;
    // The pass landing (labels, refill info) and a display change are not a change of intent.
    const landed = { ...asked, clusterAssignments: { ...asked.clusterAssignments, A: { x: 0 } }, clusterRefillInfo: {},
      activeReadIds: { A: ['x'] }, panels: asked.panels.map((p: any) => ({ ...p, height: 400 })) };
    expect(sortWaitInvalidated(asked, landed)).toBeNull();
    for (const change of [{ _lastRestoreTime: 123 }, { start: 1001 }, { spanningOnly: !asked.spanningOnly }, { minFootprints: 17 },
      { selectedPeaks: new Set([4]) }, { analysisSampleSeed: 'other' }, { panels: [] },
      { panels: asked.panels.map((p: any) => ({ ...p, strand: '+' })) }]) {
      expect(sortWaitInvalidated(asked, { ...asked, ...change })).toMatch(/nothing was sorted/);
    }
  });
});

describe('a projection sort under refill lays its map out from the fit', () => {
  it('sends the fit members among the map reads for a live pass only; nothing otherwise', async () => {
    const { projectionMapReadIds } = await import('../../utils/panelDisplayScope');
    const written = { a: 0, b: 0, c: 0, d: 1, x: 0 };
    const base = { a: 0, d: 1, z: 0 };
    const map = { ds: { a: 0, b: 0, c: 0, x: 0 } };
    const round = { ds: 'A' };
    // A live pass (its labels are the ones sent): the fit's members that are on the map.
    expect(projectionMapReadIds({ A: { base, written } }, round, { ds: written }, map)).toEqual({ ds: ['a'] });
    // No pass, a stale pass (other labels sent), or no fit member on the map: the 3.1.4 map of every read.
    expect(projectionMapReadIds({}, round, { ds: written }, map)).toBeUndefined();
    expect(projectionMapReadIds(undefined, round, { ds: written }, map)).toBeUndefined();
    expect(projectionMapReadIds({ A: { base, written } }, round, { ds: { ...written } }, map)).toBeUndefined();
    expect(projectionMapReadIds({ A: { base: { q: 0 }, written } }, round, { ds: written }, map)).toBeUndefined();
    // Inherited names are not fit members.
    const proto = { constructor: 0, toString: 0, a: 0 };
    expect(projectionMapReadIds({ A: { base: { a: 0 }, written: proto } }, round, { ds: proto }, { ds: proto }))
      .toEqual({ ds: ['a'] });
    // A refilled panel beside an ordinary one: the ordinary one's map is all of its reads.
    const mixed = projectionMapReadIds({ A: { base, written } }, { ds: 'A', other: 'B' }, { ds: written, other: { p: 0, q: 1 } },
      { ds: { a: 0, b: 0 }, other: { p: 0, q: 1 } });
    expect(mixed).toEqual({ ds: ['a'], other: ['p', 'q'] });
  });
});

describe('a pass that ends without landing (3.1.5 audit)', () => {
  it("reports 'failed' after the grace period; a pass that lands just after its mark clears is 'landed'", async () => {
    const { waitForRefill, REFILL_FAILED_GRACE_MS } = await import('./awaitRefill');
    seed([0], false);
    useBrowserStore.setState({ clusterRefill: true, clusterRefillRunning: { A: {} } } as any);
    const failing = waitForRefill(['A'], () => false, 10_000);
    useBrowserStore.setState({ clusterRefillRunning: {} } as any);
    const t0 = Date.now();
    expect(await failing).toBe('failed');
    expect(Date.now() - t0).toBeGreaterThanOrEqual(REFILL_FAILED_GRACE_MS - 50);
    // The result applied right after the mark clears (as useClusterRefill does): landed.
    useBrowserStore.setState({ clusterRefillRunning: { A: {} } } as any);
    const landing = waitForRefill(['A'], () => false, 10_000);
    useBrowserStore.setState({ clusterRefillRunning: {} } as any);
    const requestKey = refillRequestKey(useBrowserStore.getState() as any, 'A', {}, { revision: 0, ready: true })!;
    useBrowserStore.getState().setClusterAssignments('A', { a: 0, b: 1, c: 2, d: 0, e: 0 }, { mirror: false, labelSpace: 'fit:1' });
    const written = useBrowserStore.getState().clusterAssignments.A;
    useBrowserStore.setState({ clusterRefillInfo: { A: { requestKey, total: 5, counts: {}, added: 1, base: { a: 0, b: 1, c: 2, d: 0 },
      written, labelSpace: 'fit:1' } } } as any);
    expect(await landing).toBe('landed');
  }, 15_000);

  it("a change of the panel's focus, selection or filters during the wait stops the sort; another panel's does not", async () => {
    const { sortWaitInvalidated } = await import('./awaitRefill');
    seed([0], true);
    const asked = useBrowserStore.getState() as any;
    for (const change of [{ clusterFocus: { ...asked.clusterFocus, A: new Set([1]) } }, { selectedClusters: { ...asked.selectedClusters, A: new Set([2]) } },
      { filteredReadIds: { ...asked.filteredReadIds, A: ['a'] } }]) {
      expect(sortWaitInvalidated(asked, { ...asked, ...change }, ['A'])).toMatch(/nothing was sorted/);
    }
    expect(sortWaitInvalidated(asked, { ...asked, clusterFocus: { ...asked.clusterFocus, Z: new Set([1]) } }, ['A'])).toBeNull();
  });
});
