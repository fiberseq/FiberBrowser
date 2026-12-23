/** Audit 63 o1: the molecule fold is per anchor (only the records reaching it), joint states join by molecule,
 *  the result never depends on record order, and a state id that names an Object.prototype key folds like any other. */
import { describe, expect, it } from 'vitest';
import { normalizeRuleSet } from './schema';
import { jointStates, labelReads, precomputedEvaluation, stateTable, type StateInput, type StateRead } from './engine';

const rules = normalizeRuleSet({ states: [{ id: 'bound', label: 'Bound', targetLayers: ['tf'], sizeMin: 5, sizeMax: 60, window: { from: -50, to: 50 } }] });
const anchors = [
  { id: 'a1', kind: 'site' as const, chrom: 'c', pos: 1000, strand: '.' as const, label: 'a1' },
  { id: 'a2', kind: 'site' as const, chrom: 'c', pos: 5000, strand: '.' as const, label: 'a2' },
];
const piece = (start: number, tf: number, mol = 'm1', id = 'r1'): StateRead =>
  ({ dataset: 'd', id, molecule: mol, start, end: start + 400, calls: { tf: [[tf, tf + 20]] } });

describe('State rules fold (audit 63 o1)', () => {
  it('a piece of the molecule at another anchor never turns this anchor\'s state "."', () => {
    const near1 = piece(800, 1000), near2 = piece(4800, 5000);
    const one = (reads: StateRead[]): StateInput => ({ chrom: 'c', reads, anchors, datasets: ['d'] });
    const t = stateTable(labelReads(one([near1, near2]), rules), one([near1, near2]), rules);
    expect(t.map(r => [r.anchor, r.k, r.n])).toEqual([['a1', 1, 1], ['a2', 1, 1]]);
  });

  it('joint states join by molecule: two molecules of one read name stay two, in any record order', () => {
    const x = [piece(800, 1000, 'libA:r1'), piece(4800, 5000, 'libA:r1'), piece(800, 1300, 'libB:r1'), piece(4800, 5300, 'libB:r1')];
    const input = (reads: StateRead[]): StateInput => ({ chrom: 'c', reads, anchors, datasets: ['d'] });
    const run = (reads: StateRead[]) => jointStates(labelReads(input(reads), rules), 'a1', 'a2', input(reads), rules)
      .map(r => [r.key, r.total]).sort();
    expect(run(x)).toEqual([['0|0', 1], ['1|1', 1]]);
    expect(run([...x].reverse())).toEqual(run(x));
  });

  it('a state id that is an Object.prototype key ("constructor") folds', () => {
    const r2 = normalizeRuleSet({ states: [{ id: 'constructor', label: 'C', targetLayers: ['tf'], sizeMin: 5, sizeMax: 60, window: { from: -50, to: 50 } }] });
    const agree = labelReads({ chrom: 'c', reads: [piece(800, 1000), piece(800, 1000)], anchors: [anchors[0]], datasets: ['d'] }, r2);
    expect(agree.map(r => [r.states.constructor, r.calls.constructor?.length])).toEqual([['1', 2]]);
    // A negative record, then a positive one: disagreement, no throw (the row has no evaluable state left).
    expect(labelReads({ chrom: 'c', reads: [piece(800, 1300), piece(800, 1000)], anchors: [anchors[0]], datasets: ['d'] }, r2)).toEqual([]);
  });

  it('a dataset named "constructor" with no precomputed mapping is evaluated by the rules (as Python does)', () => {
    const input = { chrom: 'c', reads: [], anchors, datasets: ['constructor'], precomputed: {} };
    expect(precomputedEvaluation(input, rules).precomputed).toBe(false);
  });

  it('a record with a huge call list folds without overflowing the stack', () => {
    // 150,000 distinct matching calls (audit 63 e4: no deduplication can shrink them below a spread's limit).
    const calls: [number, number][] = Array.from({ length: 150_000 }, (_, i) => [990 - i, 1010 + i]);
    const big: StateRead = { dataset: 'd', id: 'r1', molecule: 'm1', start: 800 - 150_000, end: 1200 + 150_000, calls: { tf: calls } };
    const wide = normalizeRuleSet({ states: [{ id: 'bound', label: 'Bound', targetLayers: ['tf'], sizeMin: 5, sizeMax: null,
      window: { from: -50, to: 50 } }] });
    expect(new Set(calls.map(c => c.join(':'))).size).toBe(150_000);
    const rows = labelReads({ chrom: 'c', reads: [big, { ...big }], anchors: [anchors[0]], datasets: ['d'] }, wide);
    expect(rows[0].states.bound).toBe('1');
  });

  it('duplicate anchor ids count each molecule once (audit 63 e3)', () => {
    const input = { chrom: 'c', reads: [piece(800, 1000)], anchors: [anchors[0], { ...anchors[0] }], datasets: ['d'] };
    expect(stateTable(labelReads(input, rules), input, rules).map(r => [r.anchor, r.k, r.n])).toEqual([['a1', 1, 1]]);
  });
});
