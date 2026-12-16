/** Codex round 1 #6: Overview pooled panels of different fits by cluster id (counts, profiles, drags mixed patterns). */
import { describe, expect, it } from 'vitest';
import { keysInOneLabelSpace } from '../sharedClusterOrder';

describe('Overview combines only one fit', () => {
  it('keeps the panels in the first panel\'s label space', () => {
    const s = { clusterLabelSpace: { a: 'fit:1', b: 'fit:2', c: 'fit:1' } };
    expect(keysInOneLabelSpace(s, ['a', 'b', 'c'])).toEqual(['a', 'c']);
    expect(keysInOneLabelSpace(s, ['b', 'a'])).toEqual(['b']);
  });
  it('old sessions without spaces stay one numbering; an SV split stands alone', () => {
    expect(keysInOneLabelSpace({}, ['a', 'b'])).toEqual(['a', 'b']);
    expect(keysInOneLabelSpace({ svSplits: { a: {} } }, ['a', 'b'])).toEqual(['a']);
  });
});
