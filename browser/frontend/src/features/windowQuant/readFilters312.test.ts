/**
 * Quantify uses the reads the panel shows (3.1.2): every read request it makes carries the read track's filters
 * (Min footprints with -1 and its auto-relax to 0, uncalled reads, spanning, duplicates, QC-fail, footprint quality),
 * so under-called and uncalled reads the view hides never enter its numbers.
 *
 * The mocked server answers /api/reads/compact as the real one does (services/read_selection.py): a read with fewer
 * footprint calls than min_footprints is left out, and a read without calls unless hide_uncalled=false.
 */
import { describe, expect, it, vi } from 'vitest';
import type { CompactRead } from '../../components/tracks/read-track/types';

// The view 0–2000. Well-called reads: 8 nucleosomes each, the window 0–1000 fully covered by calls. Under-called
// reads (an under-deaminated molecule): 2 short calls. Uncalled: no calls at all.
const well = (i: number) => ({ id: `w${i}`, intervals: [[0, 2000, 1]], layers: { nuc: { intervals: Array.from({ length: 8 }, (_, k) => [k * 125, k * 125 + 125, 125]) } } });
const under = (i: number) => ({ id: `u${i}`, intervals: [[0, 2000, 1]], layers: { nuc: { intervals: [[100, 247, 147], [1500, 1647, 147]] } } });
const uncalled = (i: number) => ({ id: `n${i}`, intervals: [[0, 2000, 1]], layers: {} });
const ALL = [...Array.from({ length: 6 }, (_, i) => well(i)), ...Array.from({ length: 6 }, (_, i) => under(i)), ...Array.from({ length: 4 }, (_, i) => uncalled(i))];
const calls = (r: { layers: { nuc?: { intervals: unknown[] } } }) => r.layers.nuc?.intervals.length ?? 0;

const urls: string[] = [];
vi.mock('../../api/sharedFetch', () => ({
  fetchJson: vi.fn(async (url: string) => {
    urls.push(url);
    const q = new URLSearchParams(url.split('?')[1]);
    const min = Number(q.get('min_footprints') || 0);
    const hide = q.get('hide_uncalled') !== 'false';
    const reads = ALL.filter(r => (calls(r) === 0 ? !hide : calls(r) >= min));
    return { reads, total_reads: reads.length };
  }),
}));

import { loadLayers, loadSizeBand, sizeBandMeasures } from './sources';
import { applyReadFilters, quantReadFilters, readBasisText } from './readBasis';
import type { LoadContext, MeasureDef } from './measures';
import { MIN_FOOTPRINTS_ALL_READS } from '../../stores/uiSlice';

const nucMeasure = { id: 'layer:nuc', label: 'Nuc', source: 'layers', kind: 'fraction', unit: '', enrichment: true, windowed: true, available: true } as MeasureDef;
const ctxFor = (store: Record<string, unknown>): LoadContext => ({
  state: { datasets: [{ id: 'ds', data_type: 'bam', available_layers: { nuc: true } }], ...store },
  view: { chrom: 'chr1', start: 0, end: 2000, genome: null }, bounds: { from: 0, to: 1000 },
  allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] }, clusters: null, extras: {},
  sizeBand: [0, 90], layerUnits: 'exact', readSource: 'fetch', readCap: 1000, seed: 1, flankFraction: 0.1,
} as unknown as LoadContext);

/** The window's nucleosome fraction over the reads loaded (sum of layer bp over sum of covered bp). */
async function nucFraction(store: Record<string, unknown>): Promise<{ value: number; reads: number; url: string }> {
  urls.length = 0;
  const d = (await loadLayers([nucMeasure], ctxFor(store)))['layer:nuc'];
  let num = 0, den = 0;
  for (const u of d.units!.values()) { num += u[0]; den += u[1]; }
  return { value: num / den, reads: d.sampled!.ds.used, url: urls[0] };
}

describe('Quantify reads the reads the panel shows (Min footprints and the uncalled rule)', () => {
  it('Min footprints 5 (the default): under-called and uncalled reads are left out, as the read track hides them', async () => {
    const r = await nucFraction({ minFootprints: 5 });
    expect(r.url).toContain('min_footprints=5');
    expect(r.url).toContain('hide_uncalled=true');
    expect(r.reads).toBe(6);
    expect(r.value).toBeCloseTo(1, 6);
  });
  it('the numbers change with the filter: Min footprints off keeps the under-called reads (and still hides uncalled)', async () => {
    const shown = await nucFraction({ minFootprints: 5 });
    const off = await nucFraction({ minFootprints: 0 });
    expect(off.url).not.toContain('min_footprints=');
    expect(off.url).toContain('hide_uncalled=true');
    expect(off.reads).toBe(12);
    expect(off.value).toBeLessThan(shown.value - 0.3);
  });
  it('"All reads, including uncalled" (-1) shows every read, and sends no negative threshold', async () => {
    const all = await nucFraction({ minFootprints: MIN_FOOTPRINTS_ALL_READS });
    expect(all.url).toContain('hide_uncalled=false');
    expect(all.url).not.toContain('min_footprints=');
    expect(all.reads).toBe(16);
  });
  it('the other read filters go with every request: spanning, duplicates, QC-fail and footprint quality (BAM only)', async () => {
    const r = await nucFraction({ minFootprints: 5, spanningOnly: true, showDuplicateReads: true, showQcFailReads: true, minFpQuality: 30 });
    for (const p of ['spanning=true', 'include_duplicates=true', 'include_qcfail=true', 'min_fp_quality=30']) expect(r.url).toContain(p);
    const bigbed = applyReadFilters(new URLSearchParams(), quantReadFilters({ minFpQuality: 30 }), { data_type: 'bigbed' } as never);
    expect(bigbed.has('min_fp_quality')).toBe(false);
  });
  it('the size band reads the same filtered reads', async () => {
    urls.length = 0;
    const ctx = ctxFor({ minFootprints: 5 });
    await loadSizeBand(sizeBandMeasures(ctx), ctx);
    expect(urls[0]).toContain('min_footprints=5');
    expect(urls[0]).toContain('hide_uncalled=true');
  });
});

describe('the read basis line', () => {
  it('says how many reads and the filter, and which sources the filters do not reach', () => {
    expect(readBasisText({ a: { used: 4000 }, b: { used: 560 } }, quantReadFilters({ minFootprints: 5 }))).toBe('4,560 reads (Min footprints 5)');
    expect(readBasisText({ a: { used: 1 } }, quantReadFilters({ minFootprints: -1 }))).toBe('1 read (all reads, including uncalled)');
    expect(readBasisText({ a: { used: 10 } }, quantReadFilters({ minFootprints: 0, spanningOnly: true }), ['fp-families']))
      .toBe('10 reads (Min footprints off, spanning reads only); footprint families: the reads of their own run');
  });
});

describe('Quantify carries Max gap (audit 63 B-3)', () => {
  it('as a request parameter, in its key off the default, and in words like its Python twin', async () => {
    const { quantReadFilters, readFiltersKey, readFiltersText, applyReadFilters } = await import('./readBasis');
    const def = quantReadFilters({ minFootprints: 5 });
    const tight = quantReadFilters({ minFootprints: 5, hideTerminalGaps: true, terminalGapThreshold: 200 });
    const off = quantReadFilters({ minFootprints: 5, hideTerminalGaps: false });
    expect(readFiltersKey(def)).toBe('5,0,0,0,0');
    expect(new Set([def, tight, off].map(readFiltersKey)).size).toBe(3);
    expect(applyReadFilters(new URLSearchParams(), tight).get('max_terminal_gap')).toBe('200');
    expect(applyReadFilters(new URLSearchParams(), def).get('max_terminal_gap')).toBe('500');
    expect(readFiltersText(def)).toBe('Min footprints 5');
    expect(readFiltersText(tight)).toBe('Min footprints 5, Max gap 200 bp');
    expect(readFiltersText(off)).toBe('Min footprints 5, terminal gaps kept');
  });
});
