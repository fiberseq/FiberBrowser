/** Merge audit 63 Codex r2 #4: class actions (cluster into combinations, filter by class, split panels) read the
 *  states without the reads hidden with Hide read, so a hidden read forms no group and gets no assignment. */
import '../features/testSetup';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { patternGroups, shownFeatureStates } from './featureClustering';

describe('shownFeatureStates', () => {
  it('leaves out a hidden read before grouping; its counts too', async () => {
    useBrowserStore.setState({ datasets: [{ id: 'd' }], panels: [{ id: 'p', datasetId: 'd', stateKey: 'd', contentType: 'dataset' }] } as never);
    useReadActionsStore.setState({ excludedReadIds: { d: new Set(['r1']) } } as never);
    const ref = { kind: 'fp-class', source: 'j', id: 'A', datasetId: 'd' };
    const states = { features: [{ kind: 'fp-class', source: 'j', id: 'A', dataset_id: 'd', datasets: ['d'], label: 'A', members: { d: 2 }, evaluated: { d: 3 } }],
      by_dataset: { d: { r1: '1', r2: '0', r1_1: '1' } } };
    const shown = await shownFeatureStates(states as never);
    expect(Object.keys(shown.by_dataset.d)).toEqual(['r2']);
    expect(shown.features[0]).toMatchObject({ members: { d: 0 }, evaluated: { d: 1 } });
    const groups = patternGroups(shown, [ref as never]).groups;
    expect(groups.find(g => g.key === '1')).toBeUndefined();
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
  });
});
