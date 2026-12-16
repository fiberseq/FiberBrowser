/** Codex round 1 #11: a sort's reads are the panel's displayed reads (notebook filter, without hidden reads). */
import { describe, expect, it } from 'vitest';
import { displayedAssignments, displayedSortScope } from './sortScope';

describe('sort scope follows the displayed reads', () => {
  it('a notebook read filter narrows the scope, or is the scope when there was none', () => {
    expect(displayedSortScope(['a', 'b', 'c'], ['b', 'c', 'x'], undefined)).toEqual(['b', 'c']);
    expect(displayedSortScope(undefined, ['b'], undefined)).toEqual(['b']);
    expect(displayedSortScope(undefined, undefined, new Set(['a']))).toBeUndefined();
  });
  it('hidden reads leave the scope', () => {
    expect(displayedSortScope(['a', 'b'], undefined, new Set(['a']))).toEqual(['b']);
  });
  it('the projection map holds only the displayed clustered reads', () => {
    expect(displayedAssignments({ a: 0, b: 1, c: 1 }, ['a', 'b'], new Set(['b']))).toEqual({ a: 0 });
    expect(displayedAssignments({ a: 0, b: 1 }, undefined, undefined)).toEqual({ a: 0, b: 1 });
  });
});

describe('Cluster run paths keep hidden reads out (Codex round 1 #13)', () => {
  it('a duplicated panel with hidden reads under its own key sends its window', async () => {
    const { datasetPathKeepsHiddenReads } = await import('./sortScope');
    const windows = [{ result_key: 'ds', dataset_id: 'ds' }, { result_key: 'panel-2', dataset_id: 'ds' }];
    expect(datasetPathKeepsHiddenReads(windows, {})).toBe(true);
    // The original hides a read its copy shows: the copy must not lose it, so each window goes.
    expect(datasetPathKeepsHiddenReads(windows, { ds: new Set(['r']) })).toBe(false);
    expect(datasetPathKeepsHiddenReads(windows, { 'panel-2': new Set(['r']) })).toBe(false);
    expect(datasetPathKeepsHiddenReads(windows, { ds: new Set(['r']), 'panel-2': new Set(['r']) })).toBe(true);
    // A source panel re-keyed by duplication: its hidden reads are under its own key, not the dataset id.
    expect(datasetPathKeepsHiddenReads([{ result_key: 'src', dataset_id: 'ds' }], { src: new Set(['r']) })).toBe(false);
  });
});
