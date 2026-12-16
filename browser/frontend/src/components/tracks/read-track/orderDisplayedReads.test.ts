/** Codex round 1 #14: a notebook's read order sorted the reads before the clusters, so a panel with one could draw
 * its clusters interleaved, unlike every other panel of the fit. */
import { describe, expect, it } from 'vitest';
import { orderDisplayedReads } from './readFilter';

const reads = ['a', 'b', 'c', 'd'].map(id => ({ id }));
const assignments = { a: 0, b: 1, c: 0, d: 1 };

describe('read track draw order', () => {
  it('clusters in the shared order first; a notebook order only within each cluster', () => {
    const out = orderDisplayedReads(reads, { jupyterOrder: ['d', 'a', 'b', 'c'], readSortOrder: [], clusterOrder: [1, 0], assignments, hasCluster: true });
    expect(out.map(r => r.id)).toEqual(['d', 'b', 'a', 'c']);
  });
  it('the sort\'s read order within clusters, as before', () => {
    const out = orderDisplayedReads(reads, { jupyterOrder: [], readSortOrder: ['c', 'a', 'd', 'b'], clusterOrder: [0, 1], assignments, hasCluster: true });
    expect(out.map(r => r.id)).toEqual(['c', 'a', 'd', 'b']);
  });
  it('without clusters, a notebook order is the order', () => {
    const out = orderDisplayedReads(reads, { jupyterOrder: ['d', 'c'], readSortOrder: ['a'], clusterOrder: [], assignments: {}, hasCluster: false });
    expect(out.map(r => r.id)).toEqual(['d', 'c', 'a', 'b']);
  });
});
