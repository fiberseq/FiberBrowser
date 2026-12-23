/**
 * Several windows ("one for each feature", feat/window-quant-multi): which windows a quantification computes over and
 * which measures each takes; per-window statistics (mean, sum, max) equal to the curve inside each box; the merged
 * result, its tests and TSV; the session.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { accumulateChannels, finishChannels } from '../plots/profileEngine';
import { layerChannelRead } from '../../utils/metaprofileReads';
import { setProfileReadPool } from './testPool';
import type { CompactRead } from '../../components/tracks/read-track/types';
import { buildGroups, computeQuant, mergeWindowResults, quantTsv, type WindowInfo } from './engine';
import { poolLayerData } from './sources';
import { binWindowWeights } from './windowMaths';
import { DEFAULT_QUANT_SPEC, normalizeNamedWindows, normalizeQuantSpec, statOfWindow, WINDOW_PALETTE, type NamedWindow } from './spec';
import { effectiveWindows } from './windows';
import { normalizeWindowQuant, registerWindowQuantState } from './store';
import { useBrowserStore } from '../../stores/browserStore';
import { benjaminiHochberg } from '../../utils/statistics';
import type { LoadContext, MeasureDef } from './measures';

const VIEW = { chrom: 'chr1', start: 10_000, end: 14_000, genome: null };
const W = VIEW.end - VIEW.start, RES = 500, BIN = W / RES;

function reads(n: number, seed: number): CompactRead[] {
  const out: CompactRead[] = [];
  let x = seed;
  const rnd = () => { x = (x * 1103515245 + 12345) % 2147483648; return x / 2147483648; };
  for (let i = 0; i < n; i++) {
    const s = Math.floor(rnd() * 1500), e = 2200 + Math.floor(rnd() * 1800);
    const nuc: Array<[number, number, number]> = [], tf: Array<[number, number, number]> = [];
    for (let p = s + 20; p + 150 < e; p += 160 + Math.floor(rnd() * 120)) nuc.push([p, p + 147, 147]);
    for (let p = s + 7; p + 30 < e; p += 90 + Math.floor(rnd() * 200)) tf.push([p, p + 13 + Math.floor(rnd() * 20), 20]);
    out.push({ id: `r${i}`, intervals: [[s, e, 1]], layers: { nuc: { intervals: nuc }, tf: { intervals: tf } } } as unknown as CompactRead);
  }
  return out;
}
const layer = (key: string): MeasureDef => ({ id: `layer:${key}`, label: key, source: 'layers', kind: 'fraction', unit: 'fraction of covered bp', enrichment: true, windowed: true, available: true });
const nw = (p: Partial<NamedWindow> & { id: string; from: number; to: number }): NamedWindow => ({ chrom: 'chr1', name: p.id, measures: [], stat: 'mean', color: WINDOW_PALETTE[0], ...p });

describe('which windows, which measures', () => {
  const famSpan = (id: string) => (id === 'fam:s|F1' ? { label: 'F1', from: 11_200, to: 11_240, chrom: 'chr1' } : id === 'fam:s|F2' ? { label: 'F2', from: 12_000, to: 12_030, chrom: 'chr1' } : null);
  const ms = ['layer:nuc', 'layer:tf', 'fam:s|F1', 'fam:s|F2'];
  it('a named window takes every measure without a window of its own; families get their own span (one box per feature)', () => {
    const wins = effectiveWindows({ named: [nw({ id: 'w1', name: 'TATA', from: 11_000, to: 11_100 })], measureIds: ms, spec: { bounds: 'window', familyWindows: 'own' }, familySpan: famSpan });
    expect(wins.map(w => [w.name, w.measures, !!w.auto])).toEqual([['TATA', ['layer:nuc', 'layer:tf'], false], ['F1', ['fam:s|F1'], true], ['F2', ['fam:s|F2'], true]]);
    expect(wins[1].span).toEqual({ chrom: 'chr1', from: 11_200, to: 11_240 });
    expect(new Set(wins.map(w => w.color)).size).toBe(3);
  });
  it('assigned measures: a window lists them; a family listed in a named window has no own box; shared puts families in every window', () => {
    const named = [nw({ id: 'w1', from: 11_000, to: 11_100, measures: ['layer:tf', 'fam:s|F1'] }), nw({ id: 'w2', from: 11_500, to: 11_700, stat: 'max', color: WINDOW_PALETTE[1] })];
    const own = effectiveWindows({ named, measureIds: ms, spec: { bounds: 'window', familyWindows: 'own' }, familySpan: famSpan });
    expect(own.map(w => [w.id, w.measures])).toEqual([['w1', ['layer:tf', 'fam:s|F1']], ['w2', ['layer:nuc', 'layer:tf', 'fam:s|F1']], ['fam-2', ['fam:s|F2']]]);
    const shared = effectiveWindows({ named, measureIds: ms, spec: { bounds: 'window', familyWindows: 'shared' }, familySpan: famSpan });
    expect(shared.map(w => w.measures)).toEqual([['layer:tf', 'fam:s|F1'], ms]);
    // Bounds other than a window: no windows (the region or sites).
    expect(effectiveWindows({ named, measureIds: ms, spec: { bounds: 'region', familyWindows: 'own' }, familySpan: famSpan })).toEqual([]);
    // A window without a span yet (just added) is left out.
    expect(effectiveWindows({ named: [nw({ id: 'w3', from: NaN, to: NaN })], measureIds: ms, spec: { bounds: 'window', familyWindows: 'shared' }, familySpan: famSpan })).toEqual([]);
  });
});

describe('each box\'s numbers equal the curve inside it: mean, sum and max', () => {
  const pool = reads(120, 5);
  const assignments = { ds: Object.fromEntries(pool.map((r, i) => [r.id, i % 3])) };
  const panels = [{ key: 'ds', datasetId: 'ds', label: 'DS' }];
  const curve = (rs: CompactRead[], ch: string) => finishChannels(accumulateChannels(rs.map(layerChannelRead), RES, W, 'touch'))[ch] ?? [];
  const boxStat = (arr: number[], from: number, to: number, stat: 'mean' | 'sum' | 'max') => {
    const w = binWindowWeights(RES, 0, W, from, to);
    let s = 0, ws = 0, mx = -Infinity;
    for (let i = 0; i < RES; i++) if (w[i] > 0) { s += w[i] * arr[i]; ws += w[i]; mx = Math.max(mx, arr[i]); }
    return stat === 'max' ? mx : stat === 'sum' ? s * BIN : s / ws;
  };
  beforeEach(() => setProfileReadPool('ds', { reads: pool, chrom: VIEW.chrom, start: VIEW.start, end: VIEW.end, resolution: RES }));
  const boxes: Array<{ from: number; to: number; stat: 'mean' | 'sum' | 'max' }> = [
    { from: 1203, to: 1611, stat: 'mean' }, { from: 1203, to: 1611, stat: 'sum' }, { from: 1203, to: 1611, stat: 'max' },
    { from: 2000, to: 2009, stat: 'max' }, { from: 3600, to: 3990, stat: 'sum' }];
  for (const box of boxes) {
    it(`${box.stat} over ${box.from}–${box.to}: dataset and every cluster, Nuc and TF`, () => {
      const ctx = { view: VIEW, bounds: { from: VIEW.start + box.from, to: VIEW.start + box.to }, allReads: { ...VIEW, panels }, flankFraction: 0.1, layerUnits: 'curve', readSource: 'panel' } as unknown as LoadContext;
      const data = poolLayerData(['nuc', 'tf'], ctx)!;
      const spec = normalizeQuantSpec({ ...DEFAULT_QUANT_SPEC, ci: 'none', minReads: 0, stat: statOfWindow(box.stat) });
      for (const comparison of ['datasets', 'clusters'] as const) {
        const groups = buildGroups(comparison, { panels, clusterPanels: panels, visible: [0, 1, 2].map(c => ({ cluster: c, color: '#000' })), clusterLabel: c => `C${c}` });
        const r = computeQuant({ spec, measures: [{ def: layer('nuc'), data: data['layer:nuc'] }, { def: layer('tf'), data: data['layer:tf'] }], groups, assignments, boundsBp: box.to - box.from, seed: 1 });
        for (const key of ['nuc', 'tf']) groups.forEach(g => {
          const rs = comparison === 'datasets' ? pool : pool.filter(x => assignments.ds[x.id] === g.match[0].cluster);
          const want = boxStat(curve(rs, `layer:${key}`), box.from, box.to, box.stat);
          const got = r.cells.find(c => c.measure === `layer:${key}` && c.group === g.id)!.value;
          expect(got).not.toBeNull();
          expect(got!).toBeCloseTo(want, 9);
        });
      }
    });
  }

  it('max has a bootstrap interval (the resampled group curve\'s peak, seeded) that holds the peak; exact bp and shares have no max', () => {
    const ctx = { view: VIEW, bounds: { from: VIEW.start + 1203, to: VIEW.start + 1611 }, allReads: { ...VIEW, panels }, flankFraction: 0.1, layerUnits: 'curve', readSource: 'panel' } as unknown as LoadContext;
    const data = poolLayerData(['nuc'], ctx)!;
    const groups = buildGroups('datasets', { panels, clusterPanels: [], visible: [], clusterLabel: String });
    const spec = normalizeQuantSpec({ ...DEFAULT_QUANT_SPEC, resamples: 300, minReads: 0, stat: 'max' });
    const a = computeQuant({ spec, measures: [{ def: layer('nuc'), data: data['layer:nuc'] }], groups, assignments, boundsBp: 408, seed: 2 }).cells[0];
    const b = computeQuant({ spec, measures: [{ def: layer('nuc'), data: data['layer:nuc'] }], groups, assignments, boundsBp: 408, seed: 2 }).cells[0];
    expect([a.lo, a.hi]).toEqual([b.lo, b.hi]);
    expect(a.lo!).toBeLessThanOrEqual(a.value! + 1e-12);
    expect(a.hi!).toBeGreaterThanOrEqual(a.value! - 1e-12);
    const exact = poolLayerData(['nuc'], { ...ctx, layerUnits: 'exact' } as LoadContext)!;
    const r = computeQuant({ spec, measures: [{ def: layer('nuc'), data: exact['layer:nuc'] }], groups, assignments, boundsBp: 408, seed: 2 });
    expect(r.cells[0].value).toBeNull();
    expect(r.measures[0].unavailable).toMatch(/max needs the curve/);
  });
});

describe('the merged result', () => {
  it('one entry per window × measure, carrying the window; tests adjusted again across windows; TSV with window, span and stat', () => {
    const groups = buildGroups('datasets', { panels: [{ key: 'a', datasetId: 'A', label: 'A' }, { key: 'b', datasetId: 'B', label: 'B' }], clusterPanels: [], visible: [], clusterLabel: String });
    const share: MeasureDef = { id: 'fam:x', label: 'F', source: 'fp-families', kind: 'share', unit: 'share of reads', enrichment: true, windowed: false, available: true };
    const units = (k1: number, k2: number) => new Map<string, [number, number, number, number, number, number]>([
      ...Array.from({ length: 50 }, (_, i) => [`A\u0001r${i}`, [i < k1 ? 1 : 0, 1, 0, 0, i < k1 ? 1 : 0, 1]] as [string, [number, number, number, number, number, number]]),
      ...Array.from({ length: 50 }, (_, i) => [`B\u0001s${i}`, [i < k2 ? 1 : 0, 1, 0, 0, i < k2 ? 1 : 0, 1]] as [string, [number, number, number, number, number, number]])]);
    const spec = normalizeQuantSpec({ ...DEFAULT_QUANT_SPEC, minReads: 0 });
    const r1 = computeQuant({ spec, measures: [{ def: share, data: { units: units(30, 10) } }], groups, assignments: {}, boundsBp: 20, seed: 1 });
    const r2 = computeQuant({ spec, measures: [{ def: share, data: { units: units(25, 24) } }], groups, assignments: {}, boundsBp: 60, seed: 1 });
    const w1: WindowInfo = { id: 'w1', name: 'TATA', color: WINDOW_PALETTE[0], stat: 'mean', from: 960, to: 980, span: '−40 to −20 bp' };
    const w2: WindowInfo = { id: 'w2', name: 'pause', color: WINDOW_PALETTE[1], stat: 'mean', from: 1020, to: 1080, span: '+20 to +80 bp' };
    const m = mergeWindowResults([{ window: w1, result: r1 }, { window: w2, result: r2 }], 'bh');
    expect(m.measures.map(x => [x.id, x.baseId, x.window?.name])).toEqual([['w1::fam:x', 'fam:x', 'TATA'], ['w2::fam:x', 'fam:x', 'pause']]);
    expect(m.cells.map(c => c.measure)).toEqual(['w1::fam:x', 'w1::fam:x', 'w2::fam:x', 'w2::fam:x']);
    const p1 = r1.tests['fam:x']!.p, p2 = r2.tests['fam:x']!.p;
    const q = benjaminiHochberg([p1, p2]);
    expect(m.tests['w1::fam:x']!.q).toBeCloseTo(q[0], 12);
    expect(m.tests['w2::fam:x']!.q).toBeCloseTo(q[1], 12);
    const tsv = quantTsv(m, ['h']).split('\n');
    expect(tsv[1].split('\t').slice(0, 4)).toEqual(['window', 'window_span', 'stat', 'measure']);
    expect(tsv[2].split('\t').slice(0, 3)).toEqual(['TATA', '960-980 (−40 to −20 bp)', 'mean']);
  });
});

describe('windows in the session', () => {
  beforeEach(() => { registerWindowQuantState(); });
  it('a version 1 session\'s window becomes the first named window; windows normalise', () => {
    const s = normalizeWindowQuant({ version: 1, window: { chrom: 'chr1', from: 5, to: 9 }, spec: {} });
    expect(s.windows).toEqual([{ chrom: 'chr1', from: 5, to: 9, id: 'w1', name: 'Window 1', measures: [], stat: 'mean', color: WINDOW_PALETTE[0] }]);
    expect(s.activeWindowId).toBe('w1');
    expect(normalizeNamedWindows([{ chrom: 'c', from: 1, to: 2, stat: 'bogus', color: 'red' }, { chrom: 'c', from: 3, to: 4 }]).map(w => [w.stat, w.color]))
      .toEqual([['mean', WINDOW_PALETTE[0]], ['mean', WINDOW_PALETTE[1]]]);
  });
  it('add, edit, select and remove windows; the session keeps them with their statistic and measures', async () => {
    const st = useBrowserStore.getState();
    st.setQuantWindow(null); st.setQuantWindow(null);
    for (const w of useBrowserStore.getState().windowQuant.windows) st.removeQuantWindow(w.id);
    st.setQuantWindow({ chrom: 'chr1', from: 100, to: 200 });
    const first = useBrowserStore.getState().windowQuant.activeWindowId!;
    const second = st.addQuantWindow({ name: 'pause' });
    expect(useBrowserStore.getState().windowQuant.activeWindowId).toBe(second);
    st.setQuantWindow({ chrom: 'chr1', from: 20, to: 80, relative: true });
    st.updateQuantWindow(second, { stat: 'max', measures: ['layer:tf'] });
    const wq = useBrowserStore.getState().windowQuant;
    expect(wq.windows.map(w => [w.name, w.from, w.to, !!w.relative, w.stat, w.measures])).toEqual([['Window 1', 100, 200, false, 'mean', []], ['pause', 20, 80, true, 'max', ['layer:tf']]]);
    expect(wq.windows[0].color).not.toBe(wq.windows[1].color);
    expect(wq.window).toEqual({ chrom: 'chr1', from: 20, to: 80, relative: true });
    st.setActiveQuantWindow(first);
    expect(useBrowserStore.getState().windowQuant.window).toEqual({ chrom: 'chr1', from: 100, to: 200 });
    const { applyImportedState, collectFrontendState } = await import('../../api/session');
    const frontend = JSON.parse(JSON.stringify(collectFrontendState()));
    expect(frontend.windowQuant.windows).toHaveLength(2);
    applyImportedState({ datasets: [], overlays: [], has_fasta: false, frontend, viewport: { chrom: 'chr1', start: 0, end: 1000 } });
    expect(useBrowserStore.getState().windowQuant.windows).toEqual(wq.windows);
    st.removeQuantWindow(first);
    expect(useBrowserStore.getState().windowQuant.windows.map(w => w.name)).toEqual(['pause']);
  });
});
