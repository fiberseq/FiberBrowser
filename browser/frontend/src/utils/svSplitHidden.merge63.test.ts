/** Merge audit 63 Codex 321 r1 #16: a split's cohort holds the dataset's hidden reads (any panel's Hide read). */
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { svSplitCohort } from './svAlleleSplit';

afterEach(() => useReadActionsStore.setState({ excludedReadIds: {} } as never));

describe('svSplitCohort hidden reads', () => {
  it('a read hidden in panel B is in panel A\'s split request', () => {
    useBrowserStore.setState({ datasets: [{ id: 'd' }], panels: [{ id: 'A', datasetId: 'd', stateKey: 'd' }, { id: 'B', datasetId: 'd', stateKey: 'd::B' }] } as never);
    useReadActionsStore.setState({ excludedReadIds: { 'd::B': new Set(['r9']) } } as never);
    expect(svSplitCohort('d', 'd').hidden_read_ids).toEqual(['r9']);
  });
});
