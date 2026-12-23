import { describe, expect, it } from 'vitest';
import { clampRefillDistance, fitAssignments, mergeRefill, refillBase, refillIsCurrent, refillStatusText, visibleClustersLabel } from './clusterRefill';
import { useBrowserStore } from '../../stores/browserStore';
import { refillJobs, refillRequestKey, staleRefills } from './useClusterRefill';

function state(over: Record<string, unknown> = {}): any {
  return {
    chrom: 'chr1', start: 1000, end: 5000, clusterRefill: true, clusterRefillMaxDistance: 0.5,
    clusterPatterns: {}, clusterCentroids: { 0: [0, 1], 1: [1, 0] }, clusterPeakWidths: [2],
    clusterPeakRegions: [{ start: 2000, end: 2020, mode: 'accessibility' }],
    clusterAssignments: { ds: { a: 0, b: 1 } }, clusterFocus: {}, clusterRefillInfo: {},
    activeClusterTreeNodeId: null, clusterTreeNodes: {}, filteredReadIds: {}, clusterLabelSpace: {}, clusterModelLabelSpace: null, clusterModelSignature: 'sig',
    panels: [{ id: 'p', contentType: 'dataset', datasetId: 'ds' }],
    spanningOnly: false, minFootprints: 5, dynamicOverlapMode: 'aggressive', subnucleosomalThreshold: 90,
    accessibilityThreshold: 0.5, analysisSampleSeed: 'seed', datasets: [], signalFilters: undefined,
    activeColormap: { qualityFilters: [] }, hideTerminalGaps: true, terminalGapThreshold: 500,
    ...over,
  };
}

describe('cluster refill', () => {
  it('runs nothing while no cluster is hidden', () => {
    expect(refillJobs(state())).toEqual([]);
    expect(refillJobs(state({ clusterFocus: { ds: null } }))).toEqual([]);
  });

  it('runs one pass once a cluster is hidden, and not again for another hide/show at the same view and fit', () => {
    const s = state({ clusterFocus: { ds: new Set([0]) } });
    const jobs = refillJobs(s);
    expect(jobs).toHaveLength(1);
    expect(jobs[0]).toMatchObject({ datasetId: 'ds', keys: ['ds'] });
    const done = { ...s, clusterRefillInfo: { ds: { requestKey: jobs[0].requestKey, total: 10, counts: {}, added: 0 } } };
    expect(refillJobs(done)).toEqual([]);
    expect(refillJobs({ ...done, clusterFocus: { ds: new Set([0, 1]) } })).toEqual([]);
  });

  it('runs again when a read filter, the view, the fit or a setting changes', () => {
    const s = state({ clusterFocus: { ds: new Set([0]) } });
    const key = refillRequestKey(s, 'ds');
    for (const change of [{ minFootprints: 0 }, { terminalGapThreshold: 200 }, { hideTerminalGaps: false },
      { spanningOnly: true }, { start: 1500 }, { clusterRefillMaxDistance: 0.3 }, { clusterCentroids: { 0: [0, 1], 1: [1, 0] } },
      { minFpQuality: 100 }, { showDuplicateReads: true }]) {
      expect(refillRequestKey({ ...s, ...change }, 'ds'), JSON.stringify(Object.keys(change))).not.toBe(key);
    }
  });

  it('leaves panels that keep their fit, refill off, out-of-view peaks and subcluster branches alone', () => {
    const focus = { clusterFocus: { ds: new Set([0]) } };
    expect(refillJobs(state({ ...focus, clusterRefill: false }))).toEqual([]);
    expect(refillJobs(state({ ...focus, clusterPeakRegions: [{ start: 9000, end: 9020 }] }))).toEqual([]);
    expect(refillJobs(state({ ...focus, panels: [{ id: 'p', contentType: 'dataset', datasetId: 'ds', strand: 'CT' }] }))).toEqual([]);
    expect(refillJobs(state({ ...focus, panels: [{ id: 'p', contentType: 'dataset', datasetId: 'ds', viewportOverride: { chrom: 'chr1', start: 1, end: 2 } }] }))).toEqual([]);
    expect(refillJobs(state({ ...focus, clusterCentroids: {}, clusterPatterns: {} }))).toEqual([]);
    expect(refillJobs(state({ ...focus, activeClusterTreeNodeId: 'n', clusterTreeNodes: { n: { parentId: 'r', assignments: { ds: {} } } } }))).toEqual([]);
  });

  it('keeps every fitted label and counts each cluster over the whole working set', () => {
    const merged = mergeRefill({ a: 0, b: 1 }, { a: 1, b: 1, c: 0, d: -1, e: 1 });
    expect(merged.added).toEqual({ c: 0, d: -1, e: 1 });
    expect(merged.final).toEqual({ a: 0, b: 1, c: 0, d: -1, e: 1 });
    // Exactly the working set: a fitted read the read filters now drop is not counted (the fit's map comes back later).
    const outside = mergeRefill({ a: 0, z: 1 }, { a: 1, c: 0 });
    expect(outside.final).toEqual({ a: 0, c: 0 });
    expect(outside.counts).toEqual({ 0: 2 });
    expect(merged.counts).toEqual({ 0: 2, 1: 2, '-1': 1 });
    expect(merged.total).toBe(5);
  });

  it('says how many of the visible clusters\' reads are shown', () => {
    const info = { requestKey: 'k', total: 24112, counts: { 3: 1840, 1: 3470, 0: 18000 }, added: 1 };
    expect(refillStatusText(info, [3], 1840)).toBe('Cluster 3: 1,840 of 24,112 reads (all shown)');
    expect(refillStatusText(info, [1, 3], 2000)).toBe('Clusters 1, 3: showing 2,000 of 5,310 (24,112 reads)');
    expect(visibleClustersLabel([2, -1])).toBe('Clusters 2, Unassigned');
    expect(clampRefillDistance(3)).toBe(1);
    expect(clampRefillDistance('x')).toBe(0.5);
  });

  it('starts a later pass from the fit, not from an earlier pass: stricter filters and cutoffs move reads', () => {
    const fit = { a: 0, b: 1 };
    // Pass 1 (Min footprints 0): c, d join cluster 0.
    const p1 = mergeRefill(refillBase(undefined, fit), { a: 0, b: 1, c: 0, d: 0 });
    const written = p1.final;
    const info1 = { requestKey: 'k1', total: 4, counts: p1.counts, added: 2, base: fit, written };
    // Pass 2 (Min footprints 20: b and c are filtered out; a stricter cutoff makes d Unassigned).
    const p2 = mergeRefill(refillBase(info1, written), { a: 0, d: -1 });
    expect(p2.final).toEqual({ a: 0, d: -1 });      // c is gone, d moved: nothing of pass 1 is kept as a fit label
    expect(p2.counts).toEqual({ 0: 1, '-1': 1 });
    // Assignments someone else rewrote (a new fit) are the base.
    expect(refillBase(info1, { x: 3 })).toEqual({ x: 3 });
  });

  it('turning the refill off gives the panel the fit\'s assignments back', () => {
    const fit = { a: 0, b: 1 };
    useBrowserStore.getState().setClusterAssignments('ds', { a: 0, b: 1, c: 0, d: -1 }, { mirror: false });
    const written = useBrowserStore.getState().clusterAssignments.ds;
    useBrowserStore.setState({ clusterRefill: true,
      clusterRefillInfo: { ds: { requestKey: 'k', total: 4, counts: {}, added: 2, base: fit, written } } } as any);
    useBrowserStore.getState().setClusterRefill(false);
    expect(useBrowserStore.getState().clusterAssignments.ds).toEqual(fit);
    expect(useBrowserStore.getState().clusterRefillInfo).toEqual({});
    // Not the refill's (rewritten since): left as it is.
    useBrowserStore.getState().setClusterAssignments('ds', { q: 2 }, { mirror: false });
    useBrowserStore.setState({ clusterRefill: true,
      clusterRefillInfo: { ds: { requestKey: 'k', total: 1, counts: {}, added: 0, base: fit, written } } } as any);
    useBrowserStore.getState().setClusterRefill(false);
    expect(useBrowserStore.getState().clusterAssignments.ds).toEqual({ q: 2 });
  });

  it('runs only for a panel the model\'s fit numbered, and follows the panel\'s displayed reads', () => {
    const focus = { clusterFocus: { ds: new Set([0]) } };
    // The model is fit "f1"; a panel numbered by fit "f2" keeps its labels (they name other clusters).
    expect(refillJobs(state({ ...focus, clusterModelLabelSpace: 'f1', clusterLabelSpace: { ds: 'f2' } }))).toEqual([]);
    const jobs = refillJobs(state({ ...focus, clusterModelLabelSpace: 'f1', clusterLabelSpace: { ds: 'f1' } }));
    expect(jobs).toHaveLength(1);
    expect(jobs[0].modelSpace).toBe('f1');
    expect(jobs[0].scope).toEqual({});
    // A read filter and hidden reads are the pass's scope, and change its identity.
    const filtered = state({ ...focus, filteredReadIds: { ds: new Set(['a', 'c']) } });
    const scoped = refillJobs(filtered, { ds: new Set(['c']) });
    expect(scoped[0].scope).toEqual({ read_ids: ['a', 'c'], exclude_read_ids: ['c'] });
    expect(scoped[0].requestKey).not.toBe(refillJobs(filtered)[0].requestKey);
    expect(scoped[0].requestKey).not.toBe(jobs[0].requestKey);
  });

  it('runs again after an undo or another rewrite of the assignments, and never on a fit a merge cleared', () => {
    const s = state({ clusterFocus: { ds: new Set([0]) } });
    const requestKey = refillRequestKey(s, 'ds')!;
    const written = { a: 0, b: 1, c: 0 };
    const info = { ds: { requestKey, total: 3, counts: {}, added: 1, base: { a: 0, b: 1 }, written } };
    expect(refillJobs({ ...s, clusterAssignments: { ds: written }, clusterRefillInfo: info })).toEqual([]);
    expect(refillJobs({ ...s, clusterAssignments: { ds: { a: 0, b: 1 } }, clusterRefillInfo: info })).toHaveLength(1);
    expect(refillIsCurrent(info.ds, requestKey, { a: 0, b: 1 })).toBe(false);
    // A merge (or a split by features) clears the model's signature: its patterns would bring merged clusters back.
    expect(refillJobs(state({ clusterFocus: { ds: new Set([0]) }, clusterModelSignature: null }))).toEqual([]);
  });

  it('gives the fit\'s labels back once no cluster is hidden, and saves the fit\'s labels, not the pass\'s', () => {
    const written = { a: 0, b: 1, c: 0 };
    const info = { ds: { requestKey: 'k', total: 3, counts: {}, added: 1, base: { a: 0, b: 1 }, written } };
    expect(staleRefills(state({ clusterRefillInfo: info, clusterAssignments: { ds: written } }))).toEqual(['ds']);
    expect(staleRefills(state({ clusterFocus: { ds: new Set([0]) }, clusterRefillInfo: info, clusterAssignments: { ds: written } }))).toEqual([]);
    expect(fitAssignments({ ds: written, other: { q: 1 } }, info)).toEqual({ ds: { a: 0, b: 1 }, other: { q: 1 } });
    expect(fitAssignments({ ds: { x: 2 } }, info)).toEqual({ ds: { x: 2 } });   // rewritten since: kept as it is
  });

  it('forwards unexpanded ordinary read_ids in sendRefillPass and preserves filter_groups in dynamicReassignWindows (Round 28 M3 + M5)', async () => {
    const { sendRefillPass } = await import('./useClusterRefill');
    const { dynamicReassignWindows } = await import('../../utils/clusterTargets');
    const calls: Array<Record<string, unknown>> = [];
    const origFetch = globalThis.fetch;
    globalThis.fetch = (async (_url: unknown, init?: RequestInit) => {
      calls.push(init?.body ? JSON.parse(String(init.body)) : {});
      return new Response(JSON.stringify({ results: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;
    try {
      const s = state({ clusterFocus: { ds: new Set([0]) }, filteredReadIds: { ds: new Set(['r_1_2']) } });
      const jobs = refillJobs(s);
      expect(jobs).toHaveLength(1);
      await sendRefillPass(s, jobs[0], new AbortController().signal, false);
      const vp = (calls[0]?.viewports as Array<Record<string, unknown>>)?.[0];
      // Single-level unexpanded filter_group preserves original r_1_2 so backend/frontend apply
      // single-level non-sibling matching without double-stripping or widening (Round 34 H5).
      expect(vp?.filter_groups).toEqual([['r_1_2']]);
      expect(vp?.read_ids).toBeUndefined();
      expect(vp?.fitted_read_ids).toEqual(['a', 'b']);

      // Empty read_ids stays [] (never dropped to unrestricted).
      calls.length = 0;
      const sEmpty = state({ clusterFocus: { ds: new Set([0]) }, filteredReadIds: { ds: new Set<string>() } });
      const emptyJobs = refillJobs(sEmpty);
      await sendRefillPass(sEmpty, emptyJobs[0], new AbortController().signal, false);
      const vpEmpty = (calls[0]?.viewports as Array<Record<string, unknown>>)?.[0];
      expect(vpEmpty?.read_ids).toEqual([]);

      // Round 28 M3: dynamicReassignWindows forwards conjunctive filter_groups (and omits read_ids:[])
      // for mixed qualified + QNAME filters when the matching read is absent from activeReadKeys.
      const qualR = 'alignment-record:v1:abc123';
      const dynWins = dynamicReassignWindows({
        chrom: 'chrS', start: 50000, end: 56000,
        datasets: [{ id: 'ds', name: 'ds' } as never],
        selectedDatasets: new Set(),
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds', stateKey: 'ds', collapsed: false, subTracks: [] } as never],
        filteredReadIds: { ds: new Set([qualR]) },
        jupyterReadFilter: { ds: ['r_1'] },
        activeReadKeys: {},
        clusterAssignments: { ds: { a: 0 } },
        clusterFocus: {},
      } as never, {}, ['ds'], new Set(['ds']));
      expect(dynWins).toHaveLength(1);
      expect(dynWins[0].filter_groups).toEqual([[qualR], ['r_1']]);
      expect(dynWins[0].read_ids).toBeUndefined();
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  it('ignores stale server responses without wiping live assignments or refill jobs (Round 33 H2)', async () => {
    const { applyRefillResult } = await import('./useClusterRefill');
    const { useBrowserStore } = await import('../../stores/browserStore');
    const before = useBrowserStore.getState();
    try {
      const s = state({ clusterFocus: { ds: new Set([0]) }, clusterAssignments: { ds: { a: 0, b: 1 } } });
      useBrowserStore.setState(s as never);
      const jobs = refillJobs(useBrowserStore.getState());
      expect(jobs).toHaveLength(1);
      const applied = applyRefillResult(jobs[0], { results: {}, stale: true });
      expect(applied).toBe(false);
      expect(useBrowserStore.getState().clusterAssignments.ds).toEqual({ a: 0, b: 1 });
      expect(useBrowserStore.getState().clusterRefillInfo.ds).toBeUndefined();
      expect(refillJobs(useBrowserStore.getState())).toHaveLength(1);
    } finally {
      useBrowserStore.setState(before, true);
    }
  });
});
