/**
 * Quantify by selection leaves out the reads hidden with Hide read in a dataset's panels (3.1.3's read filters, as the
 * fresh samples do), and its measure signature changes when one is hidden.
 */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { hiddenReadsKey } from './readBasis';
import { withoutHiddenReads } from './selectionSource';
import { qnameOfId } from '../../utils/recordKeys';

describe('Quantify by selection and hidden reads', () => {
  it('a lifted dataset\'s record-keyed states are hidden by the displayed read name (as the track matches it)', () => {
    const key = `lift-record:v1 ${JSON.stringify(['lib.bam', 'r5', 'chr1', 100])}`;
    expect(qnameOfId(key)).toBe('r5');
    useReadActionsStore.setState({ excludedReadIds: { pL: new Set(['r5']) } });
    const states = { features: [], by_dataset: { dL: { [key]: '1', r6: '0' } } };
    expect(withoutHiddenReads(states as never, [{ key: 'pL', datasetId: 'dL' }]).by_dataset).toEqual({ dL: { r6: '0' } });
    useReadActionsStore.setState({ excludedReadIds: {} });
  });

  it('drops the reads hidden in the dataset\'s panels only', () => {
    useReadActionsStore.setState({ excludedReadIds: { pA: new Set(['r1']), other: new Set(['r2']) } });
    const states = { features: [], by_dataset: { dA: { r1: '1', r2: '0', r3: '1' }, dB: { r1: '1' } } };
    const out = withoutHiddenReads(states as never, [{ key: 'pA', datasetId: 'dA' }, { key: 'pB', datasetId: 'dB' }]);
    expect(out.by_dataset).toEqual({ dA: { r2: '0', r3: '1' }, dB: { r1: '1' } });
        const before = hiddenReadsKey(['pA', 'pB']);
    useReadActionsStore.getState().excludeReads('pB', ['r9']);
    expect(hiddenReadsKey(['pA', 'pB'])).not.toBe(before);
    useReadActionsStore.setState({ excludedReadIds: {} });
  });
});
