/** A sort that ran as several requests (split panels, panels at other loci) gives every panel one pooled order. */
import { describe, expect, it } from 'vitest';
import { pooledClusterOrder } from './clusterOrder';

describe('pooledClusterOrder', () => {
  it('pools the clusters\' means over every request (a split panel alone would put 1 first)', () => {
    const a = { cluster_order: [0, 1], cluster_stats: { 0: { sum: 18, n: 2 }, 1: { sum: 1, n: 1 } } };
    const b = { cluster_order: [1, 0], cluster_stats: { 0: { sum: 2, n: 1 }, 1: { sum: 3, n: 1 } } };
    expect(pooledClusterOrder([a, b], true)).toEqual([0, 1]);
    expect(pooledClusterOrder([b, a], true)).toEqual([0, 1]);
    expect(pooledClusterOrder([a, b], false)).toEqual([1, 0]);
  });
  it('puts clusters without a value last and keeps clusters only one panel holds', () => {
    const a = { cluster_order: [2, 0], cluster_stats: { 0: { sum: 1, n: 1 }, 2: { sum: 0, n: 0 } } };
    const b = { cluster_order: [3], cluster_stats: { 3: { sum: 9, n: 1 } } };
    expect(pooledClusterOrder([a, b], true)).toEqual([3, 0, 2]);
  });
  it('without sums (similarity, projection): the first order with two clusters, then the others\' clusters', () => {
    expect(pooledClusterOrder([{ cluster_order: [5] }, { cluster_order: [2, 0] }, { cluster_order: [1, 0, 2] }], true))
      .toEqual([2, 0, 5, 1]);
    expect(pooledClusterOrder([{ cluster_order: [] }], true)).toBeNull();
  });
});
