/** Variants › Find's model (3.2.1 V3): the pooled table from a fixture `/api/variants/find` response. */
import { describe, expect, it } from 'vitest';
import {
  cellView, couldMatch, countedDatasets, deltaQFeatures, kindChips, noDeltaQReason, poolDatasets, rowLabel, rowRef, rowRefKind, rowsOfKind, stateSpecOf,
  FIND_HUB_SET, type PoolDataset,
} from './findModel';
import { findResponse, findSnpRow, findSvRow, snp } from './variantsTestData';
import type { FindRow } from './variantIdentity';

const POOL: PoolDataset[] = [
  { id: 'a', label: 'Sample A · aligned', kind: 'native' },
  { id: 'al', label: 'Sample A · lifted', kind: 'lifted' },
  { id: 'b', label: 'Sample B', kind: 'native' },
];
const DS = POOL.map(d => ({ id: d.id, label: d.label, kind: d.kind as 'native' | 'lifted' }));

const SNP = snp(1_203_519, { id: '1203519:snv:C/T', ref: 'C', alleles: ['C', 'T'], alt: 'T' });
const snpRow = findSnpRow(SNP, DS, { a: { carriers: 27, n: 58 }, b: { carriers: 22, n: 49 } });
const ins = findSvRow({ t: 'I', ref: 1_204_160, len: 296 }, DS, { a: { carriers: 21, n: 41 }, al: { carriers: 1, n: 2 }, b: { carriers: 1, n: 33 } },
  { seen_as: ['sv', 'diff', 'graph'], findKinds: ['svs', 'insertions', 'differences', 'bubbles'] });
const rep: FindRow = {
  variantKey: 'chrSNP|rep|1207309-1207327|240', kind: 'rep', chrom: 'chrSNP', start: 1_207_309, end: 1_207_327, length: 240, matched: true,
  seen_as: ['diff', 'graph'], findKinds: ['differences', 'bubbles'],
  aliases: [{ source: 'diff', id: 'd1', dataset: 'al', hap: 'MAT', ref_bp: 18, alt_bp: 240 }, { source: 'graph', id: 'ins:x', dataset: null }],
  cells: { a: { diff: { status: 'not_lifted' } }, al: { diff: { carriers: 1, n: 2, from: 'carriers:lifted' } }, b: { diff: { status: 'not_lifted' } } },
};
const graphOnly: FindRow = {
  variantKey: 'chrSNP|ins|1206000|80', kind: 'ins', chrom: 'chrSNP', start: 1_206_000, end: 1_206_000, length: 80, matched: false,
  seen_as: ['graph'], findKinds: ['insertions', 'bubbles'], aliases: [{ source: 'graph', id: 'ins:y', dataset: null }],
  cells: { a: { graph: { carriers: 3, n: 40, from: 'carriers:graph' } }, al: { graph: { status: 'not_bound' } }, b: { graph: { status: 'not_counted' } } },
};
const RESPONSE = findResponse(DS, [snpRow, ins, rep, graphOnly], { graph: { status: 'computed' } });

describe('Find model: the pooled table', () => {
  it('labels rows as the mock does', () => {
    expect([snpRow, ins, rep, graphOnly].map(rowLabel)).toEqual(['SNP C/T', 'INS +296 bp', 'Replacement 18→240 bp', 'INS +80 bp']);
    expect(rowLabel(findSvRow({ t: 'D', ref: 1_201_440, len: 1203 }, DS, { a: { carriers: 50, n: 52 } }))).toBe('DEL 1.2 kb');
  });

  it('small insertions at one position say what differs: their bases, else the haplotype that keeps them apart', () => {
    const small = (key: string, aliases: FindRow['aliases'], length = 3): FindRow => ({
      variantKey: key, kind: 'ins', chrom: 'chr3', start: 128_675_077, end: 128_675_077, length, matched: false, seen_as: ['diff'],
      findKinds: ['indels', 'insertions', 'differences'], aliases, cells: {} });
    // One variant seen as MAT, PAT and the graph, with the graph's bases.
    expect(rowLabel(small('chr3|ins|128675077|3|+TTT', [{ source: 'diff', id: 'm', dataset: 'al', hap: 'MAT' }]))).toBe('INS +3 bp (+TTT)');
    // No bases (no graph): MAT and PAT stay apart, and the labels say which is which.
    const rows = [small('chr3|ins|128675077|3|@al:MAT', [{ source: 'diff', id: 'm', dataset: 'al', hap: 'MAT' }]),
      small('chr3|ins|128675077|3|@al:PAT', [{ source: 'diff', id: 'p', dataset: 'al', hap: 'PAT' }])];
    expect(rows.map(rowLabel)).toEqual(['INS +3 bp · MAT', 'INS +3 bp · PAT']);
    // +T and +G at one anchor: two labels.
    expect(['chr3|ins|9000|1|+T', 'chr3|ins|9000|1|+G'].map(k => rowLabel(small(k, [], 1)))).toEqual(['INS +1 bp (+T)', 'INS +1 bp (+G)']);
    // Long bases are shortened; SV-scale insertions keep their plain label.
    expect(rowLabel(small('chr3|ins|1|20|+ACGTACGTACGTACGTACGT', [], 20))).toBe('INS +20 bp (+ACGTACGTACGT…)');
    expect(rowLabel(ins)).toBe('INS +296 bp');
  });

  it('a cell per dataset: share and n, or what was not computed, never left out', () => {
    expect(cellView(snpRow, POOL[0])).toMatchObject({ share: 27 / 58, n: 58, source: 'snp' });
    // The lifted dataset is not SNP-scanned: it says so.
    expect(cellView(snpRow, POOL[1])).toMatchObject({ text: '— (lifted: not scanned)', status: 'lifted_not_scanned' });
    expect(cellView(ins, POOL[1])).toMatchObject({ share: 0.5, n: 2, source: 'diff' });
    expect(cellView(rep, POOL[0])).toMatchObject({ text: '— (not lifted)' });
    expect(cellView(graphOnly, POOL[0])).toMatchObject({ share: 3 / 40, source: 'graph' });
    expect(cellView(graphOnly, POOL[2], 40)).toMatchObject({ text: 'not counted', status: 'not_counted' });
    expect(cellView(graphOnly, POOL[2], 40).title).toContain('40');
    const unscanned = findSnpRow(SNP, DS, { a: { carriers: 27, n: 58 } });
    expect(cellView(unscanned, POOL[2])).toMatchObject({ text: 'not scanned', status: 'not_scanned' });
  });

  it('"not matched" only where another dataset could have reported the variant by the same source', () => {
    const lone = findSnpRow(SNP, DS, { a: { carriers: 27, n: 58 } });
    expect(couldMatch(lone, POOL)).toBe(true);    // b is aligned too
    expect(couldMatch(lone, POOL.slice(0, 2))).toBe(false);   // only a lifted twin: never SNP-scanned
    expect(couldMatch(snpRow, POOL)).toBe(false);   // matched
    expect(couldMatch(graphOnly, POOL)).toBe(false);
  });

  it('kind chips: All, then the kinds whose source exists, with counts', () => {
    expect(kindChips(POOL, RESPONSE).map(c => [c.key, c.count])).toEqual([
      ['all', 4], ['snps', 1], ['indels', 0], ['svs', 1], ['insertions', 2], ['differences', 2], ['bubbles', 3]]);
    // Aligned BAMs only, no graph: no Differences or Graph bubbles chip; before the first answer, no counts.
    expect(kindChips([POOL[0]], null).map(c => [c.key, c.count])).toEqual([['all', null], ['snps', null], ['indels', null], ['svs', null], ['insertions', null]]);
    expect(rowsOfKind(RESPONSE.rows, 'insertions').map(r => r.variantKey)).toEqual([ins.variantKey, graphOnly.variantKey]);
    expect(rowsOfKind(RESPONSE.rows, 'all')).toHaveLength(4);
  });

  it('the pool: BAM and lifted datasets shown in read panels, in panel order; not other references or insert-expanded carriers', () => {
    const datasets = [{ id: 'a', data_type: 'bam', label: 'A' }, { id: 'al', data_type: 'bam_livelift', label: 'A lifted' },
      { id: 'bb', data_type: 'bigbed', label: 'peaks' }, { id: 'alt', data_type: 'bam', label: 'carriers' }, { id: 'g', data_type: 'bam', label: 'other ref' }];
    const panels = [
      { contentType: 'dataset', datasetId: 'al' }, { contentType: 'dataset', datasetId: 'a' }, { contentType: 'dataset', datasetId: 'a' },
      { contentType: 'dataset', datasetId: 'bb' }, { contentType: 'dataset', datasetId: 'alt', altAllele: {} }, { contentType: 'dataset', datasetId: 'g', genome: 'dm6' },
      { contentType: 'variants' },
    ];
    expect(poolDatasets(panels, datasets, d => String(d.label)).map(d => [d.id, d.kind])).toEqual([['al', 'lifted'], ['a', 'native']]);
  });

  it('selection refs: an SV row is the SV row feature; a SNP row the hub var.snp hit; the rest a Find hub hit', () => {
    expect(rowRefKind(ins)).toBe('sv');
    expect(rowRef(ins, POOL)).toMatchObject({ kind: 'sv', source: 'a', id: 'I:1204160:296', datasetId: 'a', variantKey: ins.variantKey });
    const s = rowRef(snpRow, POOL);
    expect(s).toMatchObject({ kind: 'var-snp', source: 'browser:snp:a:k1', id: 'snp:a:chrSNP:1203519:snv:C/T' });
    expect(s.hubHit).toMatchObject({ hasStates: true, stateSpec: { kind: 'snp', alleles: ['C', 'T'], alt: 'T' } });
    // A difference is its dataset's own record (Codex r3: the pooled key as its id lost it when the pool changed).
    expect(rowRef(rep, POOL)).toMatchObject({ kind: 'var-diff', source: 'browser:diff:al', id: 'd1', datasetId: 'al', variantKey: rep.variantKey,
      aliases: [{ source: 'diff', dataset: 'al', id: 'd1', hap: 'MAT' }, { source: 'graph', dataset: null, id: 'ins:x' }] });
    expect(rowRef(graphOnly, POOL)).toMatchObject({ id: 'ins:y', variantKey: graphOnly.variantKey });
    // A graph bubble seen in one dataset: its genotype is the insertion's read state (the native CIGAR rule).
    expect(rowRef(graphOnly, POOL)).toMatchObject({ kind: 'graph-bubble', source: FIND_HUB_SET });
    expect(rowRef(graphOnly, POOL).hubHit).toMatchObject({ hasStates: true, datasets: ['a'] });
  });

  it('Δ / q features: one per row with per-read states, asked of the datasets with counts only', () => {
    expect(stateSpecOf(ins)).toEqual({ kind: 'sv', t: 'I', length: 296 });
    expect(stateSpecOf(rep)).toMatchObject({ kind: 'difference', target: { target_type: 'geometry', alt_bp: 240 } });
    expect(stateSpecOf(graphOnly)).toEqual({ kind: 'sv', t: 'I', length: 80 });
    expect(countedDatasets(snpRow, POOL)).toEqual(['a', 'b']);
    const features = deltaQFeatures(RESPONSE.rows, POOL);
    // (rep is counted in the lifted dataset only: nothing to compare.)
    expect(features.map(f => f.key)).toEqual([snpRow.variantKey, ins.variantKey]);
    const ref = features[0].refs[0];
    expect(ref).toMatchObject({ source: FIND_HUB_SET, id: snpRow.variantKey });
    expect(ref.hubHit).toMatchObject({ setId: FIND_HUB_SET, hitId: snpRow.variantKey, datasets: ['a', 'b'] });
    expect(features[1].refs[0].hubHit?.datasets).toEqual(['a', 'al', 'b']);
    expect(noDeltaQReason(graphOnly, POOL)).toMatch(/one dataset only/);
    expect(deltaQFeatures(RESPONSE.rows, POOL, 1)).toHaveLength(1);
  });
});
