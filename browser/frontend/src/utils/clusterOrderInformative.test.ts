/** Codex round 2 #9: a sort split into requests whose own values each tie still takes the pooled order. */
import { describe, expect, it } from 'vitest';
import { pooledClusterOrder, pooledClusterOrderInformative } from './clusterOrder';

describe('pooled no-op rounds', () => {
  it('two filtered copies, each tied on its own, pool into a real order', () => {
    const a = { cluster_order: [0, 1], cluster_stats: { 0: { sum: 0, n: 99 }, 1: { sum: 0, n: 1 } } };
    const b = { cluster_order: [0, 1], cluster_stats: { 0: { sum: 10, n: 1 }, 1: { sum: 990, n: 99 } } };
    expect(pooledClusterOrderInformative([a, b])).toBe(true);
    expect(pooledClusterOrder([a, b], true)).toEqual([1, 0]);
    expect(pooledClusterOrderInformative([a])).toBe(false);
  });
});
