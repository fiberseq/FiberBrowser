/** Merge audit 63 Codex 321 r2 #5 (browser half): Inspect sends the displayed view to lifted carriers too. */
import { expect, it } from 'vitest';
import { carrierView } from './useInspectData';

it('native and lifted carriers get the view; a graph alias does not', () => {
  expect(carrierView('native', [0, 10])).toEqual([0, 10]);
  expect(carrierView('lifted', [0, 10])).toEqual([0, 10]);
  expect(carrierView('graph', [0, 10])).toBeNull();
});
