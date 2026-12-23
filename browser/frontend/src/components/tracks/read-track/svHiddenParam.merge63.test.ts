/** Merge audit 63 Codex 32 r3 #1 / #15 (panel half): a panel asking for an SV summary sends the reads it hides. */
import { expect, it } from 'vitest';
import { svHiddenParam } from './useReadTrackData';

it('sv_hidden_reads only with a summary and hidden reads', () => {
  expect(svHiddenParam(true, new Set(['b', 'a']))).toBe('["a","b"]');
  expect(svHiddenParam(false, new Set(['a']))).toBe('');
  expect(svHiddenParam(true, new Set())).toBe('');
  expect(svHiddenParam(true, undefined)).toBe('');
});
