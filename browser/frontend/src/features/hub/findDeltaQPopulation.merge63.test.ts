/** Merge audit 63 Codex 321 r1 #9: Find's Δ/q requests carry the displayed population captured once per computation
 *  (every read filter on the URL, Hide read, the Spanning view), and a different population is another computation. */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { clearFindDeltaQCache, computeFindDeltaQ, deltaQBody, type DeltaQPopulation } from './findDeltaQ';

const feature = { key: 'f', label: 'F', chrom: 'chr1', start: 1, end: 9, refs: [{ kind: 'fp-class', source: 'j', id: 'A' }] } as never;

describe('Δ/q population', () => {
  it('the body carries the pair\'s hidden reads and the view; another population asks again', async () => {
    clearFindDeltaQCache();
    const pop: DeltaQPopulation = { readQuery: '?max_terminal_gap=200', hidden: { a: ['r1'], b: [], c: ['x'] }, view: { chrom: 'chr1', start: 0, end: 10 } };
    const body = deltaQBody([feature], 'a', 'b', {}, {}, pop) as Record<string, unknown>;
    expect(body.hidden_reads).toEqual({ a: ['r1'] });
    expect(body.view).toEqual({ chrom: 'chr1', start: 0, end: 10 });
    const sent: unknown[] = [];
    const post = async (b: unknown) => { sent.push(b); return { rows: [] }; };
    await computeFindDeltaQ('run', [feature], ['b', 'a'], {}, {}, post, pop);
    await computeFindDeltaQ('run', [feature], ['b', 'a'], {}, {}, post, pop);
    expect(sent).toHaveLength(1);                                   // the same population: cached
    await computeFindDeltaQ('run', [feature], ['b', 'a'], {}, {}, post, { ...pop, readQuery: '?max_terminal_gap=500' });
    expect(sent).toHaveLength(2);
  });
});
