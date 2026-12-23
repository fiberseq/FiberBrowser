/**
 * Quantify a window: the browser's engine and its Python twin (browser/services/window_quant.py, used by headless
 * scripts and `fiberbrowser quantify`) give the same table. Both compute from tests/fixtures/window_quant/input.json
 * (real meta-locus inputs on the demo BAM: the panels' profile pools, fresh samples, clusters, bounds; plus synthetic
 * shares) and are checked against tests/fixtures/window_quant/golden.json, which this test writes with
 * FIBERBROWSER_WRITE_QUANT_GOLDEN=1. tests/test_window_quant_twin.py holds the Python side to the same file.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';

const fixtures = vi.hoisted(() => ({ fetch: new Map<string, unknown[]>() }));
vi.mock('../../api/sharedFetch', async (importOriginal) => {
  const real = await importOriginal<typeof import('../../api/sharedFetch')>();
  return {
    ...real,
    // The fresh-sample requests (sources.ts compactReads): answered from the fixture, by dataset and kind.
    fetchJson: vi.fn(async (url: string) => {
      const q = new URL(url, 'http://x').searchParams;
      const kind = q.get('include_methylation') === 'true' ? 'marks' : 'fresh';
      return { reads: fixtures.fetch.get(`${kind}|${q.get('dataset_id')}`) ?? [] };
    }),
  };
});

import { clearProfileReadPool } from '../../utils/profileReadPool';
import { setProfileReadPool } from './testPool';
import { buildGroups, computeQuant, mergeWindowResults, quantTsv, type QuantGroupDef, type QuantResult, type WindowInfo } from './engine';
import { loadLayers, loadSizeBand, SIZE_BAND_MEASURE } from './sources';
import { effectiveBounds, normalizeQuantSpec, relText, statOfWindow } from './spec';
import type { LoadContext, MeasureData, MeasureDef } from './measures';
import type { UnitSums } from './windowMaths';
import { hitsBoundsBp, measuredHits, mergeHitData, spreadOnce, type HitInterval } from './hits';

const ROOT = path.resolve(__dirname, '../../../../..');
const INPUT = path.join(ROOT, 'tests/fixtures/window_quant/input.json');
const GOLDEN = path.join(ROOT, 'tests/fixtures/window_quant/golden.json');

type Read = Record<string, unknown>;
interface Input { reads: Record<string, Read>; cases: Array<Record<string, any>> }

const input = JSON.parse(fs.readFileSync(INPUT, 'utf8')) as Input;
const R = (ids: string[]) => ids.map(id => input.reads[id]);

/** sources.ts layerMeasures / sizeBandMeasures for the fixture's measures (the twin builds the same defs). */
function defOf(id: string, hasTf: boolean): MeasureDef {
  if (id === SIZE_BAND_MEASURE) {
    return { id, label: 'Footprints in the size band', source: 'size-band', kind: 'ratio', unit: 'share of footprints in the size band', enrichment: true, windowed: true,
      note: 'footprints counted by their centre (one wider than the view, with no known centre, is left out); the band is set in Options', available: true };
  }
  const key = id.slice('layer:'.length);
  const marks = ['m6a', 'mod', 'm5c', 'deam'].includes(key);
  const labels: Record<string, string> = { tf: 'TF', fire: 'Accessibility', msp: 'Accessibility', deam: 'Deam', m6a: 'm6A', m5c: '5mC' };
  return { id, label: key === 'nuc' || key === 'footprint' ? (hasTf ? 'Nuc' : 'FP') : labels[key] ?? key, source: 'layers', kind: marks ? 'rate' : 'fraction',
    unit: marks ? 'marks per kb of read' : 'fraction of covered bp', enrichment: true, windowed: true, available: true };
}

/** Load a case's measure data over its bounds (sources.ts loaders on the fixture's pools and samples). */
async function loadCase(c: Record<string, any>) {
  const spec = normalizeQuantSpec(c.spec);
  const view = { ...c.view, genome: null };
  const panels = c.panels as Array<{ key: string; datasetId: string; label: string; datasetLabel?: string; color?: string }>;
  fixtures.fetch.clear();
  for (const [ds, ids] of c.fresh) fixtures.fetch.set(`fresh|${ds}`, R(ids));
  for (const [ds, ids] of c.marks) fixtures.fetch.set(`marks|${ds}`, R(ids));
  for (const [ds, ids] of c.size_reads) fixtures.fetch.set(`size|${ds}`, R(ids));
  for (const p of c.pools) {
    if (p.pool) setProfileReadPool(p.key, { ...p.pool, reads: R(p.pool.reads) as never });
    else clearProfileReadPool(p.key);
  }
  const ctx = {
    state: {} as never, view, bounds: { from: c.bounds.from, to: c.bounds.to }, allReads: { ...view, panels } as never, clusters: null, extras: {},
    sizeBand: [spec.sizeFrom, spec.sizeTo], layerUnits: spec.layerUnits, readSource: spec.readSource, readCap: spec.readCap, seed: spec.seed,
    flankFraction: spec.flankFraction, viewBins: c.view_bins,
  } as LoadContext;
  const defs = (c.measures as string[]).map(id => defOf(id, c.has_tf));
  const layerDefs = defs.filter(d => d.id.startsWith('layer:'));
  const data: Record<string, MeasureData> = {};
  if (layerDefs.length) Object.assign(data, await loadLayers(layerDefs, ctx));
  if (defs.some(d => d.id === SIZE_BAND_MEASURE)) {
    // loadSizeBand's request is the fresh sample's with Nuc + TF: answer it with the size fixture.
    fixtures.fetch.clear();
    for (const [ds, ids] of c.size_reads) fixtures.fetch.set(`fresh|${ds}`, R(ids));
    Object.assign(data, await loadSizeBand(defs.filter(d => d.id === SIZE_BAND_MEASURE), ctx));
  }
  return { data, defs, spec, panels };
}

async function pipeline(c: Record<string, any>) {
  const { data, defs, spec, panels } = await loadCase(c);
  const groups = buildGroups(c.comparison, { panels, clusterPanels: c.cluster_panels, visible: c.visible, clusterLabel: (k: number) => `C${k}` });
  const result = computeQuant({ spec: { ...spec, comparison: c.comparison }, measures: defs.map(def => ({ def, data: data[def.id] ?? {} })), groups,
    assignments: c.assignments, boundsBp: c.bounds.to - c.bounds.from, seed: spec.bootSeed ?? spec.seed, yScaleBaseline: c.y_baseline });
  const readSource = Object.values(data).some(d => d.readSource === 'panel') ? 'panel' : Object.values(data).some(d => d.readSource === 'fetch') ? 'fetch' : null;
  return { result, readSource };
}

function engine(c: Record<string, any>) {
  const spec = normalizeQuantSpec(c.spec);
  const measures = (c.measures as Array<{ def: MeasureDef; units: Record<string, number[]> }>).map(m => ({
    def: { ...m.def, available: true as const }, data: { units: new Map(Object.entries(m.units).map(([k, v]) => [k, v as unknown as UnitSums])) },
  }));
  return { result: computeQuant({ spec, measures, groups: c.groups as QuantGroupDef[], assignments: c.assignments, boundsBp: c.boundsBp, seed: c.seed }), readSource: null };
}

/** Several named windows (relative to the meta-locus site at x = flank): each window's bounds, measures and statistic,
 *  one result (mergeWindowResults), as useWindowQuant and the twin's compute_windows. */
async function multi(c: Record<string, any>) {
  const parts: Array<{ window: WindowInfo; result: QuantResult }> = [];
  let readSource: string | null = null;
  const anchor = { pos: c.flank as number, strand: '+' as const };
  for (const w of c.windows as Array<{ id: string; name: string; window: [number, number]; stat: 'mean' | 'sum' | 'max'; measures: string[]; color: string }>) {
    const b = effectiveBounds({ bounds: 'window' }, { chrom: c.view.chrom, from: w.window[0], to: w.window[1], relative: true }, c.view, anchor);
    // effectiveWindows: a window's own measures in its order (those picked); none listed: every measure.
    const measures = w.measures.length ? w.measures.filter(m => (c.measures as string[]).includes(m)) : (c.measures as string[]);
    const out = await pipeline({ ...c, bounds: { from: b.from, to: b.to, kind: 'window', windowMissing: false }, measures, spec: { ...c.spec, stat: statOfWindow(w.stat) } });
    readSource = readSource ?? out.readSource;
    parts.push({ window: { id: w.id, name: w.name, color: w.color, stat: w.stat, from: b.from, to: b.to, span: relText(w.window[0], w.window[1]) }, result: out.result });
  }
  return { result: mergeWindowResults(parts, normalizeQuantSpec(c.spec).adjust), readSource };
}

/** Bounds 'hits' (hits.ts): each hit loaded as its own bounds, merged into read-hit units, then the engine, as
 *  useWindowQuant does and the twin's compute_hits. */
async function hitsPipeline(c: Record<string, any>) {
  const hits = c.hits as Array<{ id: string; label: string; chrom: string; from: number; to: number }>;
  const parts: Array<Record<string, MeasureData>> = [];
  let defs: MeasureDef[] = [];
  let spec = normalizeQuantSpec(c.spec);
  let panels: Array<{ key: string; datasetId: string; label: string }> = [];
  const measured = measuredHits(hits, normalizeQuantSpec(c.spec).hitUnion);
  for (const h of measured) {
    const got = await loadCase({ ...c, bounds: { from: h.from, to: h.to, kind: 'window', windowMissing: false } });
    parts.push(got.data); defs = got.defs; spec = got.spec; panels = got.panels;
  }
  const data = mergeHitData(parts, { union: spec.hitUnion, sameReads: true, kinds: Object.fromEntries(defs.map(d => [d.id, d.kind])) });
  const groups = buildGroups(c.comparison, { panels, clusterPanels: c.cluster_panels, visible: c.visible, clusterLabel: (k: number) => `C${k}` });
  const result = computeQuant({ spec: { ...spec, comparison: c.comparison }, measures: defs.map(def => ({ def, data: data[def.id] ?? {} })), groups,
    assignments: c.assignments, boundsBp: hitsBoundsBp(measured), seed: spec.bootSeed ?? spec.seed, yScaleBaseline: c.y_baseline, hits });
  const readSource = Object.values(data).some(d => d.readSource === 'panel') ? 'panel' : Object.values(data).some(d => d.readSource === 'fetch') ? 'fetch' : null;
  return { result, readSource };
}

const clean = (v: unknown): unknown => JSON.parse(JSON.stringify(v, (_k, x) => (typeof x === 'number' && !Number.isFinite(x) ? null : x)));

// Every golden case runs the whole pipeline (the multi-window cases included): a correctness check, not a speed
// check, so it gets more than vitest's 5 s default (it takes 6-7 s alone on a loaded machine).
const GOLDEN_TIMEOUT_MS = 60_000;

describe('Quantify: the browser engine and its Python twin share a golden', () => {
  it('computes every case and matches the golden (or writes it)', async () => {
    const out: Record<string, unknown> = {};
    for (const c of input.cases) {
      const { result, readSource } = c.kind === 'engine' ? engine(c) : c.windows ? await multi(c) : c.hits ? await hitsPipeline(c) : await pipeline(c);
      out[c.name] = clean({ result, readSource, tsv: quantTsv(result, []) });
    }
    if (process.env.FIBERBROWSER_WRITE_QUANT_GOLDEN) {
      fs.writeFileSync(GOLDEN, JSON.stringify(out, null, 1));
      return;
    }
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as Record<string, unknown>;
    expect(Object.keys(out).sort()).toEqual(Object.keys(golden).sort());
    for (const name of Object.keys(golden)) expect(out[name], name).toEqual(golden[name]);
  }, GOLDEN_TIMEOUT_MS);

  it('covers both read sources, curve and exact units, every baseline kind and the share tests', () => {
    const names = input.cases.map(c => c.name);
    expect(names).toEqual(expect.arrayContaining(['curve_clusters_raw', 'fresh_layers', 'fresh_size_band_flank', 'exact_area_clusters_datasets', 'engine_shares_chi2']));
    const baselines = new Set(input.cases.map(c => c.spec?.baseline ?? 'auto'));
    for (const b of ['auto', 'flank', 'dataset', 'pooled']) expect(baselines.has(b)).toBe(true);
  });

  it('one selected hit equals that window exactly (the 3.1.1 / 3.1.2 result: same units, draws and TSV)', async () => {
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as Record<string, any>;
    // Window cases whose baseline is not the view's flank or dataset mean (over hits those read the region).
    const cases = input.cases.filter(c => c.kind !== 'engine' && !c.windows && !c.hits && c.bounds.kind === 'window' && !['flank', 'dataset'].includes(c.spec.baseline));
    expect(cases.length).toBeGreaterThanOrEqual(6);
    for (const c of cases) {
      const hit = { id: 'h', label: 'h', chrom: c.view.chrom, from: c.bounds.from, to: c.bounds.to };
      const { result, readSource } = await hitsPipeline({ ...c, spec: { ...c.spec, bounds: 'hits' }, hits: [hit], view_bins: false });
      expect(result.hits).toEqual([hit]);
      const { hits: _h, ...plain } = result;
      expect(clean({ result: plain, readSource, tsv: quantTsv(result, []) }), c.name).toEqual(golden[c.name]);
    }
  }, GOLDEN_TIMEOUT_MS);

  it('union over overlapping hits measures their merged interval: two overlapping hits equal that window exactly', async () => {
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as Record<string, any>;
    expect(golden.hits_overlap_union_exact).toBeTruthy();
    for (const name of ['hits_overlap_union_exact', 'hits_three_curve_union_sum']) {
      const c = input.cases.find(x => x.name === name)!;
      const [h1, , h3] = c.hits as Array<{ id: string; label: string; chrom: string; from: number; to: number }>;
      expect(h1.to > h3.from && h3.to > h1.from).toBe(true);   // they overlap
      const { result, readSource } = await hitsPipeline({ ...c, hits: [h1, h3] });
      const win = await pipeline({ ...c, spec: { ...c.spec, bounds: 'window' }, bounds: { from: h1.from, to: h3.to, kind: 'window', windowMissing: false } });
      const { hits: _h, ...plain } = result;
      expect(clean({ result: plain, readSource }), name).toEqual(clean({ result: win.result, readSource: win.readSource }));
    }
  }, GOLDEN_TIMEOUT_MS);

  it('the three-hit cases are read-hit units (keys carry the hit), and union keys are the reads', async () => {
    const c = input.cases.find(x => x.name === 'hits_three_curve')!;
    const hits = c.hits as Array<{ from: number; to: number }>;
    const parts: Array<Record<string, MeasureData>> = [];
    for (const h of hits) parts.push((await loadCase({ ...c, bounds: { from: h.from, to: h.to, kind: 'window', windowMissing: false } })).data);
    const pairs = mergeHitData(parts, { union: false, sameReads: true, kinds: {} })['layer:nuc'].binned!;
    const union = mergeHitData(parts, { union: true, sameReads: true, kinds: {} })['layer:nuc'].binned!;
    const n = parts.reduce((a, p) => a + p['layer:nuc'].binned!.units.size, 0);
    expect(pairs.units.size).toBe(n);
    expect([...pairs.units.keys()].every(k => /\u0002[0-2]$/.test(k))).toBe(true);
    expect(union.units.size).toBeLessThan(n);
    expect([...union.units.keys()].some(k => k.includes('\u0002'))).toBe(false);
    expect(pairs.weights.length).toBe(parts.reduce((a, p) => a + p['layer:nuc'].binned!.weights.length, 0));
  }, GOLDEN_TIMEOUT_MS);
});

// ------------------------------------------------------------------ Quantify by selection (HUB_32 P5)
// Its own fixture pair (selection_input.json / selection_golden.json): each case is a Combinations fixture case's refs
// and states with a grouping; the Python side is services/window_quant_selection.py (tests/test_window_quant_twin.py).
import type { FeatureStates } from '../../api/features';
import type { FeatureRef } from '../../stores/featureStore';
import { registerGeometryFeatures } from '../nucleosomes/geoHub';
import { registerNfr } from '../../lab/nfr/register';
import { classColumns, foldStates } from '../classSelect/model';
import { defaultSelectionMeasures, selectionGroups, selectionMeasureDefs, selectionMeasureId, selectionPlan, selectionShareData } from './selection';

const SEL_INPUT = path.join(ROOT, 'tests/fixtures/window_quant/selection_input.json');
const SEL_GOLDEN = path.join(ROOT, 'tests/fixtures/window_quant/selection_golden.json');
const COMBO_INPUT = path.join(ROOT, 'tests/fixtures/class_combinations/input.json');

function selectionCase(c: Record<string, any>, combos: Array<{ name: string; refs: FeatureRef[]; states: FeatureStates; datasets: string[] }>) {
  const combo = combos.find(x => x.name === c.combo)!;
  const columns = classColumns(combo.refs);
  const plan = selectionPlan(columns, c.groupBy, c.maxK);
  const folded = foldStates(combo.states, combo.refs, columns);
  const datasets = combo.datasets.map((id, i) => ({ id, label: `Sample ${id}`, color: ['#2563eb', '#dc2626', '#059669'][i % 3] }));
  const sg = selectionGroups(folded, plan, { notCovered: c.notCovered, datasets });
  const byShort = new Map(columns.map(col => [col.short, selectionMeasureId(col.key)]));
  const ids = c.measures ? (c.measures as string[]).map(m => byShort.get(m) ?? m) : defaultSelectionMeasures(plan);
  const defs = new Map(selectionMeasureDefs(columns).map(d => [d.id, d]));
  let data = selectionShareData(folded, columns, ids);
  const spec = normalizeQuantSpec({ ...c.spec, comparison: 'selection' });
  const hits = c.hits as HitInterval[] | undefined;
  if (hits) {
    // Over selected hits a class's share is loaded once and counts at the hits it overlaps on its chromosome (hits.ts).
    const parts = hits.map((_, i) => Object.fromEntries(ids.flatMap(id => { const x = spreadOnce(defs.get(id)!, data[id], hits)[i]; return x ? [[id, x]] : []; })));
    data = mergeHitData(parts, { union: spec.hitUnion, sameReads: true, kinds: Object.fromEntries(ids.map(id => [id, 'share' as const])) });
  }
  const result = computeQuant({ spec, measures: ids.map(id => ({ def: defs.get(id)!, data: data[id] ?? {} })), groups: sg.groups, assignments: sg.assignments,
    boundsBp: hits ? hitsBoundsBp(hits) : 0, seed: spec.bootSeed ?? spec.seed, ...(hits ? { hits } : {}) });
  return clean({ result, groups: sg.groups, counts: sg.counts, measures: ids, plan: { groupIdx: plan.groupIdx, mode: plan.mode, classes: columns.map(col => col.short) },
    tsv: quantTsv(result, []) }) as Record<string, any>;
}

describe('Quantify by selection: the browser engine and its Python twin share a golden', () => {
  it('computes every case and matches the golden (or writes it)', () => {
    registerGeometryFeatures();
    registerNfr();
    const sel = JSON.parse(fs.readFileSync(SEL_INPUT, 'utf8')) as { cases: Array<Record<string, any>> };
    const combos = JSON.parse(fs.readFileSync(COMBO_INPUT, 'utf8')).combinations;
    const out: Record<string, unknown> = {};
    for (const c of sel.cases) out[c.name] = selectionCase(c, combos);
    if (process.env.FIBERBROWSER_WRITE_QUANT_GOLDEN) {
      fs.writeFileSync(SEL_GOLDEN, JSON.stringify(out, null, 1));
      return;
    }
    const golden = JSON.parse(fs.readFileSync(SEL_GOLDEN, 'utf8')) as Record<string, unknown>;
    expect(Object.keys(out).sort()).toEqual(Object.keys(golden).sort());
    for (const name of Object.keys(golden)) expect(out[name], name).toEqual(golden[name]);
  });
});
