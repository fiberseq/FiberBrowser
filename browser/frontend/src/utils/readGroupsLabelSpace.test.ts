/** Codex round 1 #22: Clear read groups puts a panel from an older session (no recorded fit) back in the shared space. */
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { applyReadGroups, restoreReadGroups } from './readGroups';

describe('read groups and the shared cluster order', () => {
  it('after Clear, the panel follows the other sample again', () => {
    useBrowserStore.setState({
      panels: [
        { id: 'pa', contentType: 'dataset', datasetId: 'A', subTracks: [], collapsed: false, linkGroup: null },
        { id: 'pb', contentType: 'dataset', datasetId: 'B', subTracks: [], collapsed: false, linkGroup: null },
      ] as never,
      clusterAssignments: { A: { a0: 0, a1: 1, a2: 2 }, B: { b0: 0, b1: 1, b2: 2 } },
      clusterOrder: { A: [2, 1, 0], B: [2, 1, 0] },
      clusterLabelSpace: {},
    } as never);
    const applied = applyReadGroups({ byDataset: { A: { a0: 0, a1: 1, a2: 1 } }, order: [0, 1], labels: {}, patterns: {}, regions: [] } as never,
      { A: ['A'] }, 'Group reads');
    restoreReadGroups(applied);
    useBrowserStore.getState().setClusterOrder('B', [0, 1, 2]);
    expect(useBrowserStore.getState().clusterOrder.A).toEqual([0, 1, 2]);
  });
});
