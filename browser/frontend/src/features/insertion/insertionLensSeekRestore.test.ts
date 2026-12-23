/** Codex audit 63 G6 #17: a seek opened into a closed Variants panel is asked under the focus the panel restores. */
import '../testSetup';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import '../../plugins/builtinPanels';
import { useBrowserStore } from '../../stores/browserStore';
import { resetPanelMemory } from '../panelMemory';
import { setVariantsClassic } from '../variants/variantsClassicFlag';
import { lensHostFocusKey, openInsertionLens } from './insertionLensTarget';

describe('a seek into a closed Variants panel (G6 #17)', () => {
  let initial: ReturnType<typeof useBrowserStore.getState>;
  beforeEach(() => {
    initial = useBrowserStore.getState();
    resetPanelMemory();
    setVariantsClassic(false, false);
  });
  afterEach(() => { useBrowserStore.setState(initial, true); });

  it('records the restored focus as the one it was asked under', () => {
    const focusF = { kind: 'sv', id: 'I:500:100', datasetId: 'b', chrom: 'chr1' };
    useBrowserStore.setState({
      chrom: 'chr1', start: 0, end: 10000, datasets: [{ id: 'b', data_type: 'bam' }],
      panels: [{ id: 'pb', datasetId: 'b', contentType: 'dataset' },
        { id: 'v', contentType: 'variants', datasetId: null, variants: { tab: 'inspect', focus: focusF } }],
    } as never);
    // close Variants (its focus is remembered), then seek from the read menu
    useBrowserStore.setState(s => ({ panels: s.panels.filter(p => p.contentType !== 'variants') }) as never);
    openInsertionLens({ datasetId: 'b', chrom: 'chr1', pos: 2000, seek: true } as never, 'pb');
    const v = useBrowserStore.getState().panels.find(p => p.contentType === 'variants') as { insertionLens?: { focusAt?: string; seek?: boolean } } | undefined;
    expect(v?.insertionLens?.seek).toBe(true);
    expect(v?.insertionLens?.focusAt).toBe(lensHostFocusKey());
  });
});
