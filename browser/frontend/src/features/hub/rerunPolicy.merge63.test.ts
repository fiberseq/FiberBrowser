/** Merge audit 63 Codex 321 r2 #16: an association rerun's inline variant hits carry the evidence policy shown now,
 *  not the one the earlier run stamped on them. */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { setVariantStatesPolicy } from '../../api/variantStatesPolicy';
import { useBrowserStore } from '../../stores/browserStore';
import { withCurrentPolicy } from './assocRequest';

describe('withCurrentPolicy hits', () => {
  it('rebuilds a variant hit\'s state spec under the current policy', () => {
    const hubHit = { setId: 'variants:sv', hitId: 'sv1', typeId: 'var.sv', chrom: 'chr1', start: 1, end: 9, anchor: 5,
      stateSpec: { kind: 'native-sv', id: 'sv1', policy: { includeDuplicates: false } } };
    const def = { mode: 'M1', a: { kind: 'inline', hits: [{ hitId: 'sv1', chrom: 'chr1', start: 1, end: 9, anchor: 5, hubHit }] },
      options: { includeDuplicates: false } } as never;
    setVariantStatesPolicy(() => ({ includeDuplicates: true }));
    try {
      useBrowserStore.setState({ showDuplicateReads: true } as never);
      const out = withCurrentPolicy(def, useBrowserStore.getState()) as { a: { hits: Array<{ hubHit: { stateSpec: { policy: unknown } } }> } };
      expect(out.a.hits[0].hubHit.stateSpec.policy).toEqual({ includeDuplicates: true });
    } finally {
      setVariantStatesPolicy(() => null);
      useBrowserStore.setState({ showDuplicateReads: false } as never);
    }
  });
});
