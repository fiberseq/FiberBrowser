/** Codex round 1 #18: an SV allele split of one panel must not reset another sample's cluster order. */
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { applySvSplit } from './svAlleleSplit';

describe('SV allele split and the shared cluster order', () => {
  it('leaves the other sample\'s order alone', () => {
    useBrowserStore.setState({
      panels: [
        { id: 'pa', contentType: 'dataset', datasetId: 'A', subTracks: [], collapsed: false, linkGroup: null },
        { id: 'pb', contentType: 'dataset', datasetId: 'B', subTracks: [], collapsed: false, linkGroup: null },
      ] as never,
      clusterAssignments: { A: { a0: 0, a1: 1, a2: 2 }, B: { b0: 0, b1: 1, b2: 2 } },
      clusterOrder: { A: [2, 1, 0], B: [2, 1, 0] },
      clusterLabelSpace: { A: 'fit:1', B: 'fit:1' },
    } as never);
    applySvSplit('A', { chrom: 'chr1', ref: 10, end: 20, label: 'DEL', counts: {} } as never, { a0: 0, a1: 1, a2: 1 });
    expect(useBrowserStore.getState().clusterOrder.B).toEqual([2, 1, 0]);
  });
});
