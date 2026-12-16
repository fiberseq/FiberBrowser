/**
 * Per-panel clustering matched to the shared reference: which runs are matched, to what, and the model after a match.
 * (The matching itself is the server's: tests/test_shared_cluster_order.py.)
 */
import { describe, expect, it } from 'vitest';
import { fitSignature, modelAfterMatch, referenceForRun } from './referenceFitMatch';

const peaks = [{ start: 10, end: 20 }, { start: 40, end: 50 }];
const sig = fitSignature({ chrom: 'chr1', peaks, method: 'kmeans', subnucleosomalThreshold: 90, accessibilityThreshold: 0.5 });
const panel = (k: string) => ({ contentType: 'dataset', stateKey: k, datasetId: k });
const base = {
  clusterModelLabelSpace: 'fit:1',
  clusterModelSignature: sig,
  clusterCentroids: { 0: [1, 1], 1: [0, 0], 2: [1, 0] },
  clusterAssignments: { A: { a: 0, b: 1, c: 2 }, B: { d: 0 } },
  clusterLabelSpace: { A: 'fit:1', B: 'fit:1' },
  panels: [panel('A'), panel('B')],
};

describe('per-panel clustering matched to the shared reference', () => {
  it('a run over one panel while another shows the model\'s fit on the same features is matched to it', () => {
    expect(referenceForRun(base, ['B'], sig)).toEqual({ label_space: 'fit:1', centroids: base.clusterCentroids, next_id: 3 });
  });
  it('no reference: every panel re-clustered, per-panel order, or no recorded features', () => {
    expect(referenceForRun(base, ['A', 'B'], sig)).toBeNull();
    expect(referenceForRun({ ...base, clusterOrderScope: 'per-panel' }, ['B'], sig)).toBeNull();
    expect(referenceForRun({ ...base, clusterModelSignature: null }, ['B'], sig)).toBeNull();
  });
  it('Codex round 2 #2: other features are not matched (another chromosome or reference, an edited rule)', () => {
    const other = (o: Partial<Parameters<typeof fitSignature>[0]>) => fitSignature({ chrom: 'chr1', peaks, method: 'kmeans',
      subnucleosomalThreshold: 90, accessibilityThreshold: 0.5, ...o });
    expect(referenceForRun(base, ['B'], other({ chrom: 'chr2' }))).toBeNull();
    expect(referenceForRun(base, ['B'], other({ genome: 'dm6' }))).toBeNull();
    expect(referenceForRun(base, ['B'], other({ rules: [[{ id: 'r1', terms: ['x'] }], null] }))).toBeNull();
    expect(other({ chrom: '1' })).toBe(sig);
  });
  it('Codex round 2 #17: a state key no panel shows (left by a duplicated panel) is not a reference', () => {
    expect(referenceForRun({ ...base, panels: [panel('B')] }, ['B'], sig)).toBeNull();
  });
  it('Codex round 2 #1 / round 3 #4: the model keeps every reference cluster, with the matched fit\'s own centroids', () => {
    // B (two patterns) matched: C2's centroid stays, so C, clustered later, still finds the intermediate pattern;
    // B's reads are reassigned on a pan with B's own centroids (A's would fold B's 110 reads into 111).
    expect(modelAfterMatch(base.clusterCentroids, { 0: [0.9, 1], 1: [0.1, 0] })).toEqual({ 0: [0.9, 1], 1: [0.1, 0], 2: [1, 0] });
    expect(modelAfterMatch(base.clusterCentroids, { 0: [1, 1], 5: [0.5, 0.5] })[5]).toEqual([0.5, 0.5]);
  });
  it('Codex round 3 #3, #20: whole-view windows compare by their features; collapsed panels and other fits do not count', () => {
    const w = (keys: string[]) => fitSignature({ chrom: 'chr1', peaks, method: 'kmeans', windows: keys.map(() => ({ chrom: 'chr1', peaks: [{ start: 0, end: 100 }] })) });
    expect(w(['A', 'B'])).toBe(w(['B']));
    expect(referenceForRun({ ...base, panels: [{ ...panel('A'), collapsed: true }, panel('B')] }, ['B'], sig)).toBeNull();
    const other = { ...base, clusterAssignments: { ...base.clusterAssignments, Z: { z: 23 } }, clusterLabelSpace: { ...base.clusterLabelSpace, Z: 'fit:9' } };
    expect(referenceForRun(other, ['B'], sig)!.next_id).toBe(3);
  });
});
