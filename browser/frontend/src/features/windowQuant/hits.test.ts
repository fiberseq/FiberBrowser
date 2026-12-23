/** Quantify over selected hits (HUB_32 P6): the hit list from the selection, read-hit units and their union, the link
 *  back to the reads, the spec and the kept card. The engine's golden (one hit = the window; three hits = the twin) is
 *  in pythonTwinGolden.test.ts. */
import { describe, expect, it } from 'vitest';
import { cellReads, computeQuant, HIT_SEP, isMember, type QuantGroupDef } from './engine';
import { hitsBoundsBp, hitsInView, hitsText, loadOverHits, measuredHits, mergeHitData, selectionHits, spreadOnce, unionIntervals } from './hits';
import { selectionMeasureDefs } from './selection';
import { classColumns } from '../classSelect/model';
import { readSums } from './windowMaths';
import { unitKey, type MeasureData, type MeasureDef } from './measures';
import { DEFAULT_QUANT_SPEC, effectiveBounds, normalizeQuantSpec } from './spec';
import { normalizeQuantRecord } from '../plots/plotModel';
import type { FeatureRef } from '../../stores/featureStore';
import type { UnitSums } from './windowMaths';

const ref = (id: string, chrom: string | undefined, start?: number, end?: number, label?: string): FeatureRef =>
  ({ kind: 'fp-class', source: 'run', id, chrom, start, end, ...(label ? { label } : {}) }) as FeatureRef;

const share = (units: Record<string, 0 | 1>): MeasureData => ({ units: new Map(Object.entries(units).map(([r, m]) => [unitKey('ds', r), [m, 1, 0, 0, m, 1] as UnitSums])), sampled: { ds: { used: Object.keys(units).length } } });
const def: MeasureDef = { id: 'fp:a', label: 'FP a', source: 'fp', kind: 'share', unit: 'share of reads', enrichment: true, windowed: false, available: true };
const groups: QuantGroupDef[] = [{ id: 'c1', title: 'C1', dataset: 'ds', match: [{ dataset: 'ds', panelKey: 'p', cluster: 1 }] }];

describe('selected hits', () => {
  it('reads the selection: features with a span, in order, each once, capped; the rest counted', () => {
    const sel = selectionHits([ref('c1', 'chr1', 10, 50, 'Class 1'), ref('c1', 'chr1', 10, 50), ref('c2', 'chr1', 5, 5), ref('c3', undefined),
      ref('c4', 'chr2', 100, 140), ref('c5', 'chr2', 200, 210)], 2);
    expect(sel.hits.map(h => [h.chrom, h.from, h.to])).toEqual([['chr1', 10, 50], ['chr2', 100, 140]]);
    expect(sel.total).toBe(3);
    expect(sel.noSpan).toBe(2);
    expect(hitsBoundsBp(sel.hits)).toBe(40);
    expect(hitsInView(sel.hits, { chrom: 'chr1', start: 0, end: 1000 })).toBe(false);
    expect(hitsInView(sel.hits.slice(0, 1), { chrom: 'chr1', start: 0, end: 1000 })).toBe(true);
    expect(hitsText(sel, { union: false, inView: true })).toContain('the first 2 of 3');
  });

  it('one hit is the data as loaded (identity); several are read-hit pairs, or one unit per read with union', () => {
    const a = { 'fp:a': share({ r1: 1, r2: 0 }) }, b = { 'fp:a': share({ r1: 0, r3: 1 }) };
    expect(mergeHitData([a], { union: false, sameReads: true, kinds: {} })).toBe(a);
    const pairs = mergeHitData([a, b], { union: false, sameReads: true, kinds: { 'fp:a': 'share' } })['fp:a'];
    expect([...pairs.units!.keys()].sort()).toEqual([`ds\u0001r1${HIT_SEP}0`, `ds\u0001r1${HIT_SEP}1`, `ds\u0001r2${HIT_SEP}0`, `ds\u0001r3${HIT_SEP}1`]);
    expect(pairs.sampled).toEqual({ ds: { used: 2 } });
    const union = mergeHitData([a, b], { union: true, sameReads: false, kinds: { 'fp:a': 'share' } })['fp:a'];
    expect(union.units!.get(unitKey('ds', 'r1'))).toEqual([1, 1, 0, 0, 1, 1]);
    expect(union.units!.size).toBe(3);
    expect(union.sampled).toEqual({ ds: { used: 4 } });
  });

  it('a read-hit unit belongs to its read\'s cluster and links back to the read once', () => {
    const assignments = { p: { r1: 1, r2: 1, r3: 2 } };
    expect(isMember(groups[0], 'ds', `r1${HIT_SEP}1`, assignments)).toBe(true);
    const pairs = mergeHitData([{ 'fp:a': share({ r1: 1, r2: 1 }) }, { 'fp:a': share({ r1: 1, r3: 1 }) }], { union: false, sameReads: true, kinds: {} })['fp:a'];
    expect(cellReads(pairs, 'share', groups[0], assignments)).toEqual({ ds: ['r1', 'r2'] });
    const r = computeQuant({ spec: { ...DEFAULT_QUANT_SPEC, bounds: 'hits' }, measures: [{ def, data: pairs }], groups, assignments, boundsBp: 10, seed: 1,
      hits: [{ id: 'a', label: 'A', chrom: 'c', from: 0, to: 10 }] });
    expect(r.cells[0].n).toBe(3);   // r1 at two hits, r2 at one
    expect(r.hits).toHaveLength(1);
  });

  it('a measure loaded once counts only at hits on its own chromosome (same numbers on another chromosome: none)', () => {
    const hits = [{ id: '1', label: '1', chrom: 'chr1', from: 100, to: 200 }, { id: '2', label: '2', chrom: 'chr2', from: 100, to: 200 }];
    const fam: MeasureDef = { ...def, span: [120, 180], spanChrom: 'chr1' };
    const d = share({ r1: 1, r2: 0 });
    expect(spreadOnce(fam, d, hits)).toEqual([d, undefined]);
    // A selected class's share measure carries its refs' chromosome.
    const cls = selectionMeasureDefs(classColumns([ref('a', 'chr1', 120, 180, 'A')]));
    expect(cls[0].span).toEqual([120, 180]);
    expect(cls[0].spanChrom).toBe('chr1');
    expect(spreadOnce(cls[0], d, hits)).toEqual([d, undefined]);
    // Two reads of a chr1 class over a chr1 and a chr2 hit: two read-hit units, not four.
    const merged = mergeHitData(spreadOnce(cls[0], d, hits).map(x => (x ? { [cls[0].id]: x } : {})), { union: false, sameReads: true, kinds: { [cls[0].id]: 'share' } });
    expect(merged[cls[0].id].units!.size).toBe(2);
  });

  it('families load once and count at the hits they overlap; layers load per hit; progress counts the hits', async () => {
    const fam: MeasureDef = { ...def, span: [100, 120] };
    const layer: MeasureDef = { id: 'layer:nuc', label: 'Nuc', source: 'layers', kind: 'fraction', unit: 'f', enrichment: true, windowed: true, available: true };
    const calls: Array<[string[], { from: number; to: number }, string | undefined]> = [];
    const progress: number[] = [];
    const hits = [{ id: '1', label: '1', chrom: 'c', from: 90, to: 110 }, { id: '2', label: '2', chrom: 'c', from: 300, to: 320 }];
    const { data, inView } = await loadOverHits({ hits, view: { chrom: 'c', start: 0, end: 1000 }, defs: [fam, layer], union: false, onProgress: d => progress.push(d),
      load: async (defs, p) => {
        calls.push([defs.map(d => d.id), p.bounds, p.readSource]);
        return Object.fromEntries(defs.map(d => [d.id, d.kind === 'share' ? share({ r1: 1 }) : { units: new Map([[unitKey('ds', 'r1'), [5, 10, 0, 0, 5, 10] as UnitSums]]) }]));
      } });
    expect(inView).toBe(true);
    expect(calls).toEqual([[['fp:a'], { from: 0, to: 1000 }, undefined], [['layer:nuc'], { from: 90, to: 110 }, undefined], [['layer:nuc'], { from: 300, to: 320 }, undefined]]);
    expect([...data['fp:a'].units!.keys()]).toEqual([`ds\u0001r1${HIT_SEP}0`]);
    expect(data['layer:nuc'].units!.size).toBe(2);
    expect(progress).toEqual([0, 1, 2]);
    // A hit outside the view: every hit reads its own locus, a fresh sample.
    calls.length = 0;
    const out = await loadOverHits({ hits: [...hits, { id: '3', label: '3', chrom: 'd', from: 5, to: 25 }], view: { chrom: 'c', start: 0, end: 1000 }, defs: [layer], union: false,
      load: async (defs, p) => { calls.push([defs.map(d => d.id), p.bounds, p.readSource]); return {}; } });
    expect(out.inView).toBe(false);
    expect(calls.every(c => c[2] === 'fetch')).toBe(true);
  });

  it('union merges overlapping hits before measuring: a base counts once; pairs are unchanged', async () => {
    const h = (id: string, chrom: string, from: number, to: number) => ({ id, label: id, chrom, from, to });
    // Order-stable: the merged interval keeps its first member's place and id; a hit can bridge two; chromosomes apart.
    expect(unionIntervals([h('a', 'c', 0, 100), h('x', 'd', 50, 60), h('b', 'c', 50, 150)])).toEqual([h('a', 'c', 0, 150), h('x', 'd', 50, 60)]);
    expect(unionIntervals([h('a', 'c', 0, 10), h('b', 'c', 20, 30), h('m', 'c', 5, 25)])).toEqual([h('a', 'c', 0, 30)]);
    const apart = [h('a', 'c', 0, 10), h('b', 'c', 10, 20), h('z', 'c', 40, 50)];
    expect(unionIntervals(apart)).toEqual(apart);   // touching or apart: nothing to merge
    expect(measuredHits(apart, false)).toEqual(apart);
    // The audit's case: hits [0,100) and [50,150); one read over both, signal only in [50,100): the union is 50/150.
    const layer: MeasureDef = { id: 'layer:nuc', label: 'Nuc', source: 'layers', kind: 'fraction', unit: 'f', enrichment: true, windowed: true, available: true };
    const read = { start: 0, end: 150, intervals: [[50, 100]] as Array<[number, number]> };
    const load = async (_d: MeasureDef[], p: { bounds: { from: number; to: number } }) => ({ 'layer:nuc': {
      units: new Map([[unitKey('ds', 'r1'), readSums(read, { win: [p.bounds.from, p.bounds.to], flanks: [], view: [0, 150] })]]) } as MeasureData });
    const hits = [h('a', 'c', 0, 100), h('b', 'c', 50, 150)];
    const union = await loadOverHits({ hits, view: { chrom: 'c', start: 0, end: 1000 }, defs: [layer], union: true, load });
    expect([...union.data['layer:nuc'].units!.entries()]).toEqual([[unitKey('ds', 'r1'), [50, 150, 0, 0, 50, 150]]]);
    const pairs = await loadOverHits({ hits, view: { chrom: 'c', start: 0, end: 1000 }, defs: [layer], union: false, load });
    expect([...pairs.data['layer:nuc'].units!.values()].map(v => v.slice(0, 2))).toEqual([[50, 100], [50, 100]]);
  });

  it('the spec keeps bounds hits and its options; effectiveBounds gives the view; a kept card keeps its hits', () => {
    const s = normalizeQuantSpec({ bounds: 'hits', hitUnion: true, hitCap: 9 });
    expect([s.bounds, s.hitUnion, s.hitCap]).toEqual(['hits', true, 9]);
    expect(normalizeQuantSpec({}).hitUnion).toBe(false);
    expect(normalizeQuantSpec({}).hitCap).toBe(200);
    expect(effectiveBounds(s, null, { chrom: 'c', start: 10, end: 90 })).toEqual({ from: 10, to: 90, kind: 'hits', windowMissing: false });
    const rec = normalizeQuantRecord({ spec: s, window: null, bounds: { chrom: 'c', from: 10, to: 90, kind: 'hits' }, hits: [{ id: 'a', label: 'A', chrom: 'c', from: 20, to: 30 }, { chrom: 'c', from: 5, to: 5 }] });
    expect(rec?.bounds.kind).toBe('hits');
    expect(rec?.hits).toEqual([{ id: 'a', label: 'A', chrom: 'c', from: 20, to: 30 }]);
  });
});
