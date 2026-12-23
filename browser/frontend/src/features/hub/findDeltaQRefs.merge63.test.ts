/** Merge audit 63 Codex 321 r2 #15: one Δ/q computation sends the same provider refs in every request, even if the
 *  variant evidence policy changes between them. */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { setVariantStatesPolicy } from '../../api/variantStatesPolicy';
import { clearFindDeltaQCache, computeFindDeltaQ } from './findDeltaQ';

describe('Δ/q frozen refs', () => {
  it('a policy change after the first POST does not reach the second', async () => {
    clearFindDeltaQCache();
    const hit = { setId: 'variants:sv', hitId: 'sv1', typeId: 'var.sv', chrom: 'chr1', start: 1, end: 9, anchor: 5, stateSpec: { kind: 'native-sv', id: 'sv1' } };
    const feature = { key: 'f', label: 'F', chrom: 'chr1', start: 1, end: 9, refs: [{ kind: 'sv', source: 'variants:sv', id: 'sv1', hubHit: hit }] } as never;
    let policy = { includeDuplicates: false };
    setVariantStatesPolicy(() => policy);
    const sent: Array<{ features: Array<{ refs: unknown[] }> }> = [];
    const post = async (b: unknown) => { sent.push(b as never); policy = { includeDuplicates: true }; return { rows: [] }; };
    try {
      await computeFindDeltaQ('run', [feature], ['a', 'b', 'c'], {}, {}, post, { readQuery: '', hidden: {} });
    } finally { setVariantStatesPolicy(() => null); }
    expect(sent).toHaveLength(2);
    expect(JSON.stringify(sent[0].features[0].refs)).toBe(JSON.stringify(sent[1].features[0].refs));
  });
});
