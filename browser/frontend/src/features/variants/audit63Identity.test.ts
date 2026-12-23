/**
 * Codex audit 63, track D, identity (Variants 3.2.1; the Python side is tests/test_variants_audit63_identity.py):
 *
 * - D-1: a Find SNP row's insertion sits at its boundary (the base after its anchor), but its per-read states are read
 *   at the call's own position: the hub hit and the selection ref keep the SNP's anchor;
 * - D-6: a saved ref resolves only on its own chromosome (exact aliases are local ids), and Genotype never pools a SNP id
 *   across chromosomes or reads a SNP of another chromosome at the view's;
 * - D-10: Genotype's engine ref takes an insertion-major id's event allele (`+1/ref`), its length and bases from the id.
 */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import type { FeatureRef } from '../../stores/featureStore';
import { groupVariants, type FindRow, type VariantRecord } from './variantIdentity';
import { rowHubHit, rowLabel, rowRef, type PoolDataset } from './findModel';
import { describeSnp, engineRef, genotypeInputs, snpChromProblem } from './genotypeModel';
import { legacyKeyRows, resolveRefRow, rowHasRefAlias } from './variantRefIdentity';
import { svFeatureRef } from './svFeatures';
import type { VariantRef } from './variantsState';

const pool: PoolDataset[] = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'B', label: 'B', kind: 'native', colour: null }];

function rowsOf(records: VariantRecord[]): FindRow[] {
  return groupVariants(records).map(g => ({
    variantKey: g.variantKey, kind: g.kind, chrom: g.chrom, start: g.start, end: g.end, length: g.length, matched: g.matched,
    seen_as: [...new Set(g.records.map(r => r.source))],
    aliases: g.records.map(r => ({ source: r.source, id: r.id ?? null, dataset: r.dataset ?? null, ...(r.alias ?? {}) })),
    findKinds: ['indels', 'insertions'] as FindRow['findKinds'],
    cells: Object.fromEntries(g.records.filter(r => r.dataset).map(r => [r.dataset!, {
      [r.source]: { carriers: 7, n: 20, from: 'snp_scan', alleles: ['ref', '+1'], alt: '+1', variant_kind: 'ins', length: 1 } }])),
  }));
}

// The record services/variant_identity.py from_snp makes of `99:ins:ref/+1:T` (anchor 99, boundary 100).
const snpRec: VariantRecord = { source: 'snp', dataset: 'A', chrom: 'chr3', kind: 'ins', start: 100, end: 100, length: 1, id: '99:ins:ref/+1:T',
  inserted: 'T', alias: { datasetId: 'A', scan_key: 'k', id: '99:ins:ref/+1:T', pos: 99 } };
const graphRec: VariantRecord = { source: 'graph', dataset: null, chrom: 'chr3', kind: 'ins', start: 100, end: 100, length: 1, id: 'ins:t:99-100:x',
  inserted: 'T', alias: { id: 'ins:t:99-100:x' } };

describe('a SNP row is read at the call\'s own position (D-1)', () => {
  it('pools with the graph insertion at the boundary; the ref and hub hit keep the anchor', () => {
    const [row] = rowsOf([snpRec, graphRec]);
    expect([row.variantKey, row.start, row.matched]).toEqual(['chr3|ins|100|1|+T', 100, true]);
    const ref = rowRef(row, pool);
    expect([ref.kind, ref.start, ref.end, ref.hubHit?.start, ref.hubHit?.anchor]).toEqual(['var-snp', 99, 100, 99, 99]);
  });

  it('a SNP-only row\'s Δ / q hit is at the anchor too', () => {
    const recB = { ...snpRec, dataset: 'B', alias: { ...snpRec.alias, datasetId: 'B' } };
    const [row] = rowsOf([snpRec, recB]);
    const hit = rowHubHit(row, pool);
    expect(hit && [hit.start, hit.anchor, (hit.stateSpec as { kind: string }).kind]).toEqual([99, 99, 'snp']);
  });
});

describe('refs resolve on their own chromosome (D-6)', () => {
  const row = (chrom: string): FindRow => ({ variantKey: `${chrom}|ins|1000|100`, kind: 'ins', chrom, start: 1000, end: 1000, length: 100,
    matched: false, seen_as: ['sv'], findKinds: ['svs', 'insertions'], cells: {},
    aliases: [{ source: 'sv', id: 'I:1000:100', dataset: 'A', datasetId: 'A', t: 'I', ref: 1000, len: 100 }] } as unknown as FindRow);

  it('an SV id of chr1 is not the chr2 row of the same local id', () => {
    const saved = svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'A', 'chr1') as VariantRef;
    expect(rowHasRefAlias(saved, row('chr2'))).toBe(false);
    expect(resolveRefRow(saved, [row('chr2')])).toBeNull();
    expect(resolveRefRow(saved, [row('chr2'), row('chr1')])?.chrom).toBe('chr1');
    expect(resolveRefRow(saved, [row('1')])?.chrom).toBe('1');            // the same chromosome by another name
  });

  it('one SNP id on two chromosomes is two Genotype inputs, and a SNP elsewhere is not read at this view', () => {
    const snp = (chrom: string) => ({ kind: 'var-snp', source: 'browser:snp:A:k', id: `snp:A:${chrom}:99:snv:A/G`, chrom, start: 99, end: 100 }) as unknown as FeatureRef;
    const inputs = genotypeInputs([snp('chr1'), snp('chr2')], [], id => id);
    expect(inputs.map(i => i.chrom)).toEqual(['chr1', 'chr2']);
    expect(genotypeInputs([snp('chr1'), snp('1')], [], id => id)).toHaveLength(1);
    expect(snpChromProblem(genotypeInputs([snp('chr1')], [], id => id), 'chr2')).toMatch(/on chr1, not on this view's chr2/);
    expect(snpChromProblem(genotypeInputs([snp('chr1')], [], id => id), 'chr1')).toBeNull();
    // A channel tick is the shown scan's chromosome: deduplicated against a selected ref of that chromosome only.
    expect(genotypeInputs([snp('chr1')], ['99:snv:A/G'], id => id, 'chr2')).toHaveLength(2);
    expect(genotypeInputs([snp('chr1')], ['99:snv:A/G'], id => id, 'chr1')).toHaveLength(1);
  });
});

describe('an insertion-major SNP id keeps its event allele (D-10)', () => {
  it('without the scan call, alt is the insertion, with its length and bases', () => {
    const [input] = genotypeInputs([], ['99:ins:+3/ref:TTC'], id => id);
    expect(engineRef(input).snp).toEqual({ id: '99:ins:+3/ref:TTC', pos: 99, kind: 'ins', alleles: ['+3', 'ref'], alt: '+3', length: 3, inserted: 'TTC' });
  });

  it('a SNV without its call keeps the id\'s pair (the server checks it)', () => {
    const [input] = genotypeInputs([], ['5:snv:A/G'], id => id);
    expect(engineRef(input).snp).toEqual({ id: '5:snv:A/G', pos: 5, kind: 'snv', alleles: ['A', 'G'], alt: 'G', length: 1 });
  });
});

describe('audit 63 Codex m1 follow-ups: saved keys, labels', () => {
  const neighbour: FindRow = { variantKey: 'chr3|ins|99|1|+T', kind: 'ins', chrom: 'chr3', start: 99, end: 99, length: 1, matched: false,
    seen_as: ['snp'], aliases: [{ source: 'snp', id: '98:ins:ref/+1:T', dataset: 'B' }], findKinds: ['indels', 'insertions'] as FindRow['findKinds'],
    cells: {} } as unknown as FindRow;

  it('#3: a saved SNP ref whose 3.2.0 key is now a neighbour key does not resolve to the neighbour', () => {
    // 99:ins:ref/+1:T is the insertion after base 99 (boundary 100); its 3.2.0 key named the anchor, 99, which is now
    // the key of the insertion anchored at 98.
    const saved = { kind: 'var-snp', source: 'browser:snp:A:k', id: 'snp:A:chr3:99:ins:ref/+1:T', datasetId: 'A', chrom: 'chr3',
      start: 99, end: 100, variantKey: 'chr3|ins|99|1|+T' } as unknown as VariantRef;
    expect(resolveRefRow(saved, [neighbour])).toBeNull();
    const own = { ...neighbour, variantKey: 'chr3|ins|100|1|+T', start: 100, end: 100, aliases: [] } as FindRow;
    expect(resolveRefRow({ ...saved, variantKey: 'chr3|ins|100|1|+T' } as VariantRef, [neighbour, own])).toBe(own);
  });

  it('#12: a lift SNV with only its ALT known is labelled by it', () => {
    const row = { variantKey: 'chr3|snv|22000-22001|1|>C', kind: 'snv', chrom: 'chr3', start: 22000, end: 22001, length: 1, matched: false,
      seen_as: ['diff'], aliases: [{ source: 'diff', id: 'MAT:snv2', dataset: 'M', alt: 'C' }], findKinds: ['snvs'] as FindRow['findKinds'],
      cells: {} } as unknown as FindRow;
    expect(rowLabel(row)).toBe('SNP >C');
  });

  it('#16: an id of no scanned call is labelled by the one decoder', () => {
    expect(describeSnp('99:ins:+3/ref:TTC', [], 'chr1')).toBe('ins 3 bp +TTC @ 100^101');
    expect(describeSnp('99:snv:A/G', [], 'chr1')).toBe('A>G @ 100');
    expect(describeSnp('not-an-id', [], 'chr1')).toBe('not-an-id');
  });

  it('#12: an ALT-only key never takes another ALT or a pair without it (the Python twin is the same case)', () => {
    const base = 'chr3|snv|22000-22001|1';
    const rows = ['>G', 'A/T', '>C', 'A/C'].map(t => ({ variantKey: `${base}|${t}`, aliases: [{ source: 'diff', dataset: 'M' }] })) as unknown as FindRow[];
    const keys = (k: string) => legacyKeyRows({ kind: 'var-diff', id: 'x', variantKey: k } as unknown as VariantRef, rows).map(r => r.variantKey);
    expect(keys(`${base}|>C`)).toEqual([`${base}|>C`, `${base}|A/C`]);
    expect(keys(`${base}|A/C`)).toEqual([`${base}|>C`, `${base}|A/C`]);
  });
});

describe('Codex audit 63 m1 #5: SNP ticks keep their chromosome', () => {
  it('a tick on chr1 is not ticked on chr2 for the same local id, and ticking it there is a second tick', async () => {
    const { ticksOn, withTicksOn } = await import('./variantsState');
    let t = withTicksOn({ selected: [], selectedOn: {} }, 'chr1', ['99:snv:A/G']);
    expect(ticksOn(t, 'chr1')).toEqual(['99:snv:A/G']);
    expect(ticksOn(t, 'chr2')).toEqual([]);
    expect(ticksOn(t, '1')).toEqual(['99:snv:A/G']);                       // the same chromosome by another name
    t = withTicksOn(t, 'chr2', ['99:snv:A/G']);
    expect(t.selectedOn['99:snv:A/G']).toEqual(['chr1', 'chr2']);
    // un-ticking it on chr2 leaves chr1's
    t = withTicksOn(t, 'chr2', []);
    expect(ticksOn(t, 'chr1')).toEqual(['99:snv:A/G']);
    expect(ticksOn(t, 'chr2')).toEqual([]);
    t = withTicksOn(t, 'chr1', []);
    expect(t).toEqual({ selected: [], selectedOn: {} });
    // a 3.2.0 tick (no chromosome) is the shown scan's wherever it is shown
    expect(ticksOn({ selected: ['5:snv:C/T'] }, 'chr7')).toEqual(['5:snv:C/T']);
  });

  it('Genotype reads each tick on its own chromosome: one id on two chromosomes is two inputs', () => {
    const inputs = genotypeInputs([], ['99:snv:A/G'], id => id, 'chr2', { '99:snv:A/G': ['chr1', 'chr2'] });
    expect(inputs.map(i => i.chrom)).toEqual(['chr1', 'chr2']);
    expect(snpChromProblem(inputs, 'chr2')).toMatch(/on chr1, not on this view's chr2/);
    // a selected ref of the id on chr1 is the chr1 input already
    const ref = { kind: 'var-snp', source: 'browser:snp:A:k', id: 'snp:A:chr1:99:snv:A/G', chrom: 'chr1', start: 99, end: 100 } as unknown as FeatureRef;
    expect(genotypeInputs([ref], ['99:snv:A/G'], id => id, 'chr2', { '99:snv:A/G': ['chr1', 'chr2'] }).map(i => i.chrom)).toEqual(['chr1', 'chr2']);
  });

  it('a SNP ref leaving the selection takes its tick on its chromosome only', async () => {
    const { ticksAfterFeatures } = await import('./snpSelectionSync');
    const snp = (chrom: string) => ({ kind: 'var-snp', source: 'browser:snp:A:k', id: `snp:A:${chrom}:99:snv:A/G`, chrom, start: 99, end: 100 }) as unknown as FeatureRef;
    const both = ticksAfterFeatures({ selected: [], selectedOn: {} }, [], [snp('chr1'), snp('chr2')])!;
    expect(both.selectedOn['99:snv:A/G']).toEqual(['chr1', 'chr2']);
    const after = ticksAfterFeatures(both, [snp('chr1'), snp('chr2')], [snp('chr2')])!;
    expect(after).toEqual({ selected: ['99:snv:A/G'], selectedOn: { '99:snv:A/G': ['chr2'] } });
  });
});


describe('Codex audit 63 D-7 / m1 #1: a pooled Find hit names each dataset its own spec', () => {
  it("each dataset by its count's source: a SNP call at its anchor, a lift item, a graph insertion's carrier rule", async () => {
    const { rowHubHit, rowRef } = await import('./findModel');
    const { graphFeatureOfRef } = await import('./compare/compareModel');
    const counts = { carriers: 5, n: 10, status: 'ok' };
    const row = {
      variantKey: 'chr3|ins|200|1|+T', kind: 'ins', chrom: 'chr3', start: 200, end: 200, length: 1, matched: true,
      seen_as: ['snp', 'diff', 'graph'], findKinds: [],
      aliases: [
        { source: 'snp', dataset: 'A', id: '199:ins:ref/+1:T', pos: 199, scan_key: 'k' },
        { source: 'diff', dataset: 'L', id: 'MAT:7', hap: 'MAT' },
        { source: 'graph', id: 'b1', registration_id: 'reg', revisions: { g: 1 }, target: 'chr3' },
      ],
      cells: {
        A: { snp: { ...counts, alleles: ['ref', '+1'], alt: '+1', variant_kind: 'ins', length: 1 } },
        L: { diff: counts },
      },
    } as never;
    const pool = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'L', label: 'L', kind: 'lifted', colour: null }] as never;
    const hit = rowHubHit(row, pool)!;
    const by = (hit.stateSpec as { byDataset: Record<string, Record<string, unknown>> }).byDataset;
    expect(by.A).toMatchObject({ kind: 'snp', snpId: '199:ins:ref/+1:T', inserted: 'T', start: 199, end: 200 });
    expect(by.L).toMatchObject({ kind: 'difference', item_id: 'MAT:7', hap: 'MAT' });
    // a graph-only bubble past the count budget keeps its graph carrier rule (it had no stateSpec)
    const graphOnly = { ...(row as object), seen_as: ['graph'], aliases: [(row as { aliases: unknown[] }).aliases[2]], cells: {} } as never;
    const g = rowHubHit(graphOnly, pool)!;
    expect(g.stateSpec).toMatchObject({ kind: 'graph', carriers: { registration_id: 'reg', feature: 'b1' } });
    expect(g.datasets).toEqual(['A', 'L']);
    // and Compare opens it from the Find ref (its registration kept on the ref's aliases)
    expect(graphFeatureOfRef(rowRef(graphOnly, pool))).toMatchObject({ registrationId: 'reg', revisions: { g: 1 }, target: 'chr3', position: 200 });
  });
});

describe('Codex audit 63 D-18: a pooled scan asked again is restored, or scanned again when gone', () => {
  it("returning to Min footprints 5 restores that scan as the dataset's latest; an evicted one is scanned again", async () => {
    const { poolScanKey, rememberPoolScan, restorePoolScan, clearPoolScans } = await import('./useVariantFind');
    const { useVariantsStore } = await import('./variantsState');
    clearPoolScans();
    const region = { chrom: 'chr1', start: 0, end: 1000 };
    const scan = (k: string) => ({ scan_key: k, dataset_id: 'B', snps: [], region }) as never;
    const at5 = poolScanKey('B', region, { min_footprints: 5 } as never, false, false);
    useVariantsStore.getState().putScan(scan('B@5'));
    rememberPoolScan(at5, 'B@5');
    useVariantsStore.getState().putScan(scan('B@10'));
    expect(useVariantsStore.getState().latest.B).toBe('B@10');
    expect(restorePoolScan(at5)).toBe('restored');
    expect(restorePoolScan(at5)).toBe('kept');
    expect(useVariantsStore.getState().latest.B).toBe('B@5');
    useVariantsStore.setState({ scans: {} });
    expect(restorePoolScan(at5)).toBe(false);          // the store let it go: scanned again
    expect(restorePoolScan(at5)).toBe(false);
  });
});

describe('Codex audit 63 D-16: the lens and Identify input belong to the focus they were opened for', () => {
  it('a lens kept from an earlier insertion is not the focus; a seek and the same insertion are', async () => {
    const { lensIsFocus } = await import('./inspect/inspectModel');
    const { sameChrom } = await import('../../utils/chromAliases');
    const { svFeatureRef } = await import('./svFeatures');
    const ins = svFeatureRef({ t: 'I', ref: 1000, len: 300 } as never, 'A', 'chr1') as never;
    const del = svFeatureRef({ t: 'D', ref: 5000, len: 800 } as never, 'A', 'chr1') as never;
    const lens = { datasetId: 'A', chrom: 'chr1', ref: 1000, len: 300 };
    expect(lensIsFocus(lens, ins, null, sameChrom)).toBe(true);
    expect(lensIsFocus(lens, del, null, sameChrom)).toBe(false);
    expect(lensIsFocus({ ...lens, datasetId: 'B' }, ins, null, sameChrom)).toBe(false);
    expect(lensIsFocus({ datasetId: 'A', chrom: 'chr1', seek: true }, del, null, sameChrom)).toBe(true);
    expect(lensIsFocus(lens, undefined, null, sameChrom)).toBe(true);
  });

  it("a graph allele chosen for one focus is tagged with it, and an answer for an old focus is dropped", async () => {
    const { focusIdentity, identifyAllele, useAlleleIdentify } = await import('./inspect/alleleIdentify');
    const a = focusIdentity({ kind: 'var-graph', id: 'g1', datasetId: null, chrom: 'chr1' });
    expect(a).not.toBe(focusIdentity({ kind: 'var-graph', id: 'g2', datasetId: null, chrom: 'chr1' }));
    identifyAllele('ACGT', 'chr1', 10, 'hap1', 'A', 'reg|p', a);
    expect(useAlleleIdentify.getState().input?.focusKey).toBe(a);
    useAlleleIdentify.getState().set(null);
  });
});

describe('Codex audit 63 D-17 / G3 #16: SNP Inspect and ticks keep dataset, chromosome and allele', () => {
  const snp = (id: string, pos: number, kind = 'ins', length = 1) => ({ id, pos, kind, length, alleles: ['ref', '+1'], maf: 0.4, depth: 30 });
  const scanOf = (key: string, ds: string, chrom: string, snps: unknown[]) => ({ scan_key: key, dataset_id: ds, region: { chrom, start: 0, end: 1000 }, snps }) as never;

  it('never another allele at the same position, nor a call on another chromosome', async () => {
    const { snpOfFocus } = await import('./inspect/SnpFocus');
    const focus = { kind: 'var-snp', id: 'snp:B:chr1:99:ins:ref/+1:T', datasetId: 'B', chrom: 'chr1', start: 99, end: 99, source: 'browser:snp:B' } as never;
    expect(snpOfFocus(focus, scanOf('k', 'B', 'chr1', [snp('99:ins:ref/+1:G', 99)]))).toBeNull();
    expect(snpOfFocus(focus, scanOf('k', 'B', 'chr2', [snp('99:ins:ref/+1:T', 99)]))).toBeNull();
    expect(snpOfFocus(focus, scanOf('k', 'B', 'chr1', [snp('99:ins:ref/+1:G', 99), snp('99:ins:ref/+1:T', 99)]))?.id).toBe('99:ins:ref/+1:T');
    // A 3.2.0 id without bases names the one call it fits; with two it names none.
    const old = { ...(focus as object), id: 'snp:B:chr1:99:ins:ref/+1' } as never;
    expect(snpOfFocus(old, scanOf('k', 'B', 'chr1', [snp('99:ins:ref/+1:T', 99)]))?.id).toBe('99:ins:ref/+1:T');
  });

  it("the scan a ref names, never another chromosome's scan of its dataset", async () => {
    const { scanOfSnpFocus } = await import('./inspect/SnpFocus');
    const chr2 = scanOf('B|chr2|0|1000', 'B', 'chr2', []);
    const store = { scans: { 'B|chr2|0|1000': chr2 }, latest: { B: 'B|chr2|0|1000' } };
    const focus = { kind: 'var-snp', id: 'snp:B:chr1:5:snv:A/G', datasetId: 'B', chrom: 'chr1', source: 'browser:snp:B' } as never;
    expect(scanOfSnpFocus(focus, store as never, undefined, chr2)).toBeNull();
    const evicted = { ...(focus as object), source: 'browser:snp:B:B|chr1|0|1000' } as never;
    expect(scanOfSnpFocus(evicted, store as never, undefined, chr2)).toBeNull();
  });

  it("a hub SNP link opens its own scan's call, and a bare id held by two datasets opens nothing", async () => {
    const { snpFocus } = await import('./variantsOpeners');
    const { useVariantsStore } = await import('./variantsState');
    useVariantsStore.setState({ scans: { a: scanOf('a', 'A', 'chr1', [snp('99:ins:ref/+1:T', 99)]), b: scanOf('b', 'B', 'chr1', [snp('99:ins:ref/+1:T', 99)]) } } as never);
    expect(snpFocus('99:ins:ref/+1:T')).toBeNull();
    expect(snpFocus('99:ins:ref/+1:T', { scan: 'b' })).toMatchObject({ datasetId: 'B', chrom: 'chr1', source: 'browser:snp:B:b', start: 99, end: 99 });
    expect(snpFocus('99:ins:ref/+1:T', { dataset: 'A', chrom: 'chr1' })?.datasetId).toBe('A');
    useVariantsStore.setState({ scans: {} } as never);
  });

  it('a channel click ticks on its own chromosome; removing a chip keeps the same id on another chromosome', async () => {
    const { refIsSnpInput } = await import('./genotypeModel');
    const on1 = { kind: 'var-snp', id: 'snp:A:chr1:5:snv:A/G', chrom: 'chr1' } as never;
    const on2 = { kind: 'var-snp', id: 'snp:A:chr2:5:snv:A/G', chrom: 'chr2' } as never;
    expect(refIsSnpInput(on1, '5:snv:A/G', 'chr1')).toBe(true);
    expect(refIsSnpInput(on2, '5:snv:A/G', 'chr1')).toBe(false);
    const { selectSnp, ticksOn, variantsPanelState } = await import('./variantsState');
    const { useBrowserStore } = await import('../../stores/browserStore');
    useBrowserStore.setState({ chrom: 'chr1' } as never);
    selectSnp('7:snv:C/T', false, 'chr2');       // a chr2 panel's channel while the view is on chr1
    expect(ticksOn(variantsPanelState(), 'chr2')).toEqual(['7:snv:C/T']);
    expect(ticksOn(variantsPanelState(), 'chr1')).toEqual([]);
  });

  it("a SNP focus without a key is the call its id names (not always a one-base SNV)", async () => {
    const { describeFocus } = await import('./inspect/inspectModel');
    expect(describeFocus({ kind: 'var-snp', id: 'snp:A:chr1:99:ins:ref/+3:TTT', chrom: 'chr1', source: 'x' } as never)).toMatchObject({ kind: 'ins', start: 100, end: 100, length: 3 });
    expect(describeFocus({ kind: 'var-snp', id: 'snp:A:chr1:99:del:ref/-4', chrom: 'chr1', source: 'x' } as never)).toMatchObject({ kind: 'del', start: 99, end: 103, length: 4 });
  });
});

describe("Codex audit 63 G3 #6: Find's Δ / q never reads a graph carrier rule silently", () => {
  it('a row read by the graph rule is left out of Δ / q, and its cell says why', async () => {
    const { deltaQFeatures, noDeltaQReason } = await import('./findModel');
    const counts = { carriers: 5, n: 10, status: 'ok' };
    const graphOnly = { variantKey: 'chr3|ins|200|300', kind: 'ins', chrom: 'chr3', start: 200, end: 200, length: 300, matched: true,
      seen_as: ['graph'], findKinds: [], aliases: [{ source: 'graph', id: 'b1', registration_id: 'reg', revisions: { g: 1 }, target: 'chr3' }],
      cells: { A: { graph: counts }, B: { graph: counts } } } as never;
    const pool = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'B', label: 'B', kind: 'native', colour: null }] as never;
    expect(deltaQFeatures([graphOnly], pool)).toEqual([]);
    expect(noDeltaQReason(graphOnly, pool)).toMatch(/graph carrier rule/);
  });
});

describe('Codex audit 63 G3 #3 / #4 / #5: each dataset by the rule Find counted it by', () => {
  const counts = { carriers: 5, n: 10, status: 'ok' };
  const pool = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'B', label: 'B', kind: 'native', colour: null },
    { id: 'L', label: 'L', kind: 'lifted', colour: null }] as never;
  const row = {
    variantKey: 'chr3|ins|1000|100', kind: 'ins', chrom: 'chr3', start: 1000, end: 1000, length: 100, matched: true,
    seen_as: ['sv', 'diff'], findKinds: [],
    aliases: [{ source: 'sv', dataset: 'A', id: 'I:1000:100', t: 'I', ref: 1000, len: 100 }, { source: 'diff', dataset: 'L', id: 'MAT:7', hap: 'MAT' }],
    cells: {
      A: { sv: counts },
      B: { sv: { ...counts, observed: false, spec: { t: 'I', ref: 1000, len: 100, ref_end: 1200 } } },
      L: { diff: { ...counts, spec: { item_id: 'MAT:7', pos: 1005, end: 1005 } } },
    },
  } as never;

  it('an inferred native count and a lift item at its own boundary have their specs', async () => {
    const { rowHubHit } = await import('./findModel');
    const by = (rowHubHit(row, pool)!.stateSpec as { byDataset: Record<string, Record<string, unknown>> }).byDataset;
    expect(by.B).toMatchObject({ kind: 'sv', t: 'I', length: 100, ref_end: 1200, start: 1000 });
    expect(by.L).toMatchObject({ kind: 'difference', item_id: 'MAT:7', start: 1005 });
  });

  it("an SV tick on the merged row carries the pooled hit, and Genotype's engine ref sends it", async () => {
    const { rowRef } = await import('./findModel');
    const { engineRef, genotypeInputs } = await import('./genotypeModel');
    const ref = rowRef(row, pool) as { pooledHit?: { stateSpec?: { byDataset?: Record<string, unknown> } } };
    expect(Object.keys(ref.pooledHit?.stateSpec?.byDataset ?? {}).sort()).toEqual(['A', 'B', 'L']);
    const [input] = genotypeInputs([ref as never], [], id => id);
    expect(engineRef(input)).toMatchObject({ kind: 'sv', hit: { stateSpec: { byDataset: { L: { kind: 'difference' } } } } });
  });
});

describe('Codex audit 63 G3 #17: Compare hands a replacement to the hub with its replaced span', () => {
  it('the hit names ref_end; a pooled tick hands over its per-dataset rules', async () => {
    const { withHubHit } = await import('./compare/compareHandoffs');
    const { svFeatureRef } = await import('./svFeatures');
    const rep = svFeatureRef({ t: 'I', ref: 1000, len: 300, end: 1200, ref_len: 200, alt_len: 500 } as never, 'A', 'chr1') as never;
    expect((withHubHit(rep).hubHit as { stateSpec: Record<string, unknown> }).stateSpec).toMatchObject({ kind: 'sv', t: 'I', ref_end: 1200 });
    const pooledHit = { setId: 'browser:variants-find', stateSpec: { kind: 'sv', byDataset: {} } } as never;
    expect(withHubHit({ ...(rep as object), pooledHit } as never).hubHit).toBe(pooledHit);
  });
});

describe('Codex audit 63 G3 #4: a dataset past the count budget keeps the graph carrier rule', () => {
  it('counted datasets by their own rule; the rest by the graph rule', async () => {
    const { rowHubHit } = await import('./findModel');
    const counts = { carriers: 5, n: 10, status: 'ok' };
    const row = { variantKey: 'chr3|ins|200|300', kind: 'ins', chrom: 'chr3', start: 200, end: 200, length: 300, matched: true,
      seen_as: ['sv', 'graph'], findKinds: [],
      aliases: [{ source: 'sv', dataset: 'A', id: 'I:200:300', t: 'I', ref: 200, len: 300 }, { source: 'graph', id: 'b1', registration_id: 'reg', revisions: { g: 1 }, target: 'chr3' }],
      cells: { A: { sv: counts, graph: { status: 'not_counted' } }, B: { sv: { status: 'not_counted' }, graph: { status: 'not_counted' } } } } as never;
    const pool = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'B', label: 'B', kind: 'native', colour: null }] as never;
    const hit = rowHubHit(row, pool)!;
    expect(hit.datasets).toEqual(['A', 'B']);
    const by = (hit.stateSpec as { byDataset: Record<string, Record<string, unknown>> }).byDataset;
    expect(by.A.kind).toBe('sv');
    expect(by.B).toMatchObject({ kind: 'graph', carriers: { feature: 'b1' } });
  });
});

describe("Codex audit 63 G3 #6: Δ / q leaves out only the datasets read by the graph rule", () => {
  it('two counted datasets keep Δ / q; the one past the budget (graph rule) is left out', async () => {
    const { deltaQFeatures } = await import('./findModel');
    const counts = { carriers: 5, n: 10, status: 'ok' };
    const row = { variantKey: 'chr3|ins|200|300', kind: 'ins', chrom: 'chr3', start: 200, end: 200, length: 300, matched: true,
      seen_as: ['sv', 'graph'], findKinds: [],
      aliases: [{ source: 'sv', dataset: 'A', id: 'I:200:300', t: 'I', ref: 200, len: 300 }, { source: 'sv', dataset: 'B', id: 'I:200:300', t: 'I', ref: 200, len: 300 },
        { source: 'graph', id: 'b1', registration_id: 'reg', revisions: { g: 1 }, target: 'chr3' }],
      cells: { A: { sv: counts }, B: { sv: counts }, C: { sv: { status: 'not_counted' }, graph: { status: 'not_counted' } } } } as never;
    const pool = ['A', 'B', 'C'].map(id => ({ id, label: id, kind: 'native', colour: null })) as never;
    const [f] = deltaQFeatures([row], pool);
    const hit = f.refs[0].hubHit as { datasets: string[]; stateSpec: { byDataset: Record<string, unknown> } };
    expect(hit.datasets).toEqual(['A', 'B']);
    expect(Object.keys(hit.stateSpec.byDataset).sort()).toEqual(['A', 'B']);
  });
});

describe('Codex audit 63 G4 #15: Δ / q by each dataset\'s own rule, even under a top-level graph spec', () => {
  it('a graph-discovered row with native rules in A and B keeps Δ / q; the graph-ruled dataset is named', async () => {
    const { deltaQFeatures, graphRuledDatasets, rowHubHit } = await import('./findModel');
    const counts = { carriers: 5, n: 10, status: 'ok' };
    const spec = { t: 'I', ref: 200, len: 300 };
    const row = { variantKey: 'chr3|ins|200|300', kind: 'ins', chrom: 'chr3', start: 200, end: 200, length: 300, matched: true,
      seen_as: ['graph'], findKinds: [],
      aliases: [{ source: 'graph', id: 'b1', registration_id: 'reg', revisions: { g: 1 }, target: 'chr3' }],
      cells: { A: { graph: { status: 'not_counted' }, sv: { ...counts, observed: false, spec } },
        B: { graph: { status: 'not_counted' }, sv: { ...counts, observed: false, spec } },
        C: { graph: counts } } } as never;
    const pool = ['A', 'B', 'C'].map(id => ({ id, label: id, kind: 'native', colour: null })) as never;
    const hit = rowHubHit(row, pool)!;
    const by = (hit.stateSpec as { byDataset?: Record<string, { kind?: string }> }).byDataset ?? {};
    expect([by.A?.kind, by.B?.kind]).toEqual(['sv', 'sv']);
    const [f] = deltaQFeatures([row], pool);
    expect((f.refs[0].hubHit as { datasets: string[] }).datasets).toEqual(['A', 'B']);
    expect([...graphRuledDatasets(row, pool)]).toEqual(['C']);
  });
});

describe('Codex audit 63 G4 #10: a replacement keeps its shape through hand-offs', () => {
  it('opening the lens keeps the richer focus; an already-ticked SV is handed to the hub with its hit', async () => {
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { openVariantsLens } = await import('../insertion/insertionLensTarget');
    const { handOffQuantify } = await import('./compare/compareHandoffs');
    const rep = svFeatureRef({ t: 'I', ref: 1000, len: 300, end: 1200, ref_len: 200, alt_len: 300 } as never, 'A', 'chr1') as VariantRef;
    const before = useBrowserStore.getState();
    useBrowserStore.setState({ panels: [{ id: 'v', contentType: 'variants', variants: { focus: rep } }], selectedFeatures: [] } as never);
    openVariantsLens({ datasetId: 'A', chrom: 'chr1', pos: 1000, ref: 1000, len: 300, tolerance: 20, lenMin: 50, flank: 500 } as never);
    const focus = (useBrowserStore.getState().panels.find(p => p.contentType === 'variants') as { variants: { focus: unknown } }).variants.focus;
    expect(focus).toEqual(rep);
    // a bare tick of the same SV, already selected: upgraded with the hit (its replaced span) before the hand-off
    const bare = { ...(rep as object) } as FeatureRef & { hubHit?: unknown };
    delete bare.hubHit;
    useBrowserStore.setState({ selectedFeatures: [bare] } as never);
    handOffQuantify(rep);
    const sel = useBrowserStore.getState().selectedFeatures as Array<{ hubHit?: { stateSpec?: Record<string, unknown> } }>;
    expect(sel).toHaveLength(1);
    expect(sel[0].hubHit?.stateSpec).toMatchObject({ kind: 'sv', t: 'I', ref_end: 1200 });
    useBrowserStore.setState(before, true);
  });
});

describe('Codex audit 63 G4 #11: SNP ticks keep dataset and chromosome', () => {
  it('an ID-only forwarded ref keeps its chromosome; a channel tick of a shared insertion id ticks its dataset\'s row only', async () => {
    const { genotypeInputs } = await import('./genotypeModel');
    const [input] = genotypeInputs([{ kind: 'var-snp', source: 's', id: 'snp:A:chr2:99:snv:A/G' } as never], [], id => id);
    expect(input).toMatchObject({ chrom: 'chr2', datasetId: 'A', key: 'snp:chr2:99:snv:A/G' });
    const { rowSelected } = await import('./findActions');
    const pool = [{ id: 'A', label: 'A', kind: 'native', colour: null }, { id: 'B', label: 'B', kind: 'native', colour: null }] as never;
    const rowOf = (ds: string) => ({ variantKey: `chr1|ins|501|2|${ds}`, kind: 'ins', chrom: 'chr1', start: 501, end: 501, length: 2, matched: true,
      seen_as: ['snp'], findKinds: [], aliases: [{ source: 'snp', dataset: ds, id: '500:ins:ref/+2', scan_key: 'k' }], cells: {} }) as never;
    const ticksIn = { '500:ins:ref/+2': ['A'] };
    expect(rowSelected(rowOf('A'), pool, [], ['500:ins:ref/+2'], [rowOf('A')], ticksIn)).toBe(true);
    expect(rowSelected(rowOf('B'), pool, [], ['500:ins:ref/+2'], [rowOf('B')], ticksIn)).toBe(false);
    // (a tick that names no dataset: every row of its id, as in 3.2.0)
    expect(rowSelected(rowOf('B'), pool, [], ['500:ins:ref/+2'], [rowOf('B')], {})).toBe(true);
  });
});

describe('Codex audit 63 M1 #18: each action its usable source; one insertion position everywhere', () => {
  it('Compare of a lift insertion that gained a SNP alias compares the lift target, not a SNP refusal', async () => {
    const { compareSubject } = await import('./compare/compareModel');
    const focus = { kind: 'var-snp', source: 'browser:snp:A:k', id: 'snp:A:chr1:99:ins:ref/+3:TTC', chrom: 'chr1', start: 99, end: 100, label: 'INS +3' } as never;
    const target = { target_id: 'MAT:7', revision: 1, target_type: 'geometry', chrom: 'chr1', ref_start: 100, ref_end: 100, alt_bp: 3 };
    const s = compareSubject({} as never, focus, false, [{ dataset: 'L', target }]);
    expect(s).toMatchObject({ kind: 'variant', request: { kind: 'difference', dataset_id: 'L', target } });
    expect(compareSubject({} as never, focus, false, [])).toMatchObject({ kind: 'snp' });
  });

  it('Find, Copy and the SNP channel name an insertion by one between-bases position', async () => {
    const { rowPosition } = await import('./findModel');
    const { rowCopyText } = await import('./findActions');
    const { snpLabel } = await import('./variantsState');
    const row = { kind: 'ins', chrom: 'chr1', start: 100, end: 100, length: 3, variantKey: 'chr1|ins|100|3', aliases: [], cells: {}, seen_as: ['snp'] } as never;
    expect(rowPosition(row)).toBe('100^101');
    expect(rowCopyText(row)).toContain('chr1:100^101');
    expect(snpLabel({ pos: 99, kind: 'ins', ref: null, alleles: ['ref', '+3'], alt: '+3', length: 3 } as never, 'chr1')).toMatch(/^chr1:100\^101 /);
    expect(rowPosition({ ...(row as object), kind: 'snv', end: 101 } as never)).toBe('101');
  });
});

describe('Codex audit 63 G5 #1 / #20: Find and linkage requests carry the hidden reads', () => {
  it("findBody sends hidden_reads; a Variants request sends its dataset's hidden reads", async () => {
    const { findBody } = await import('./useVariantFind');
    const b = findBody({ region: { chrom: 'chr1', start: 0, end: 10 }, datasets: ['A'], policy: {} as never, minLen: 50, params: {} as never,
      duplicates: false, qcfail: false, failing: false, hiddenReads: { A: ['r1'] } } as never);
    expect(b?.hidden_reads).toEqual({ A: ['r1'] });
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const { linkageHidden } = await import('./api');
    useBrowserStore.setState({ datasets: [{ id: 'A' }], panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }] } as never);
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r2', 'r1']) } } as never);
    expect(linkageHidden('A')).toEqual({ hidden_read_ids: ['r1', 'r2'] });
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    expect(linkageHidden('A')).toEqual({});
  });
});

describe('Codex audit 63 G5 #10: a saved Find row’s hit goes with its SV / SNP ref, whichever field holds it', () => {
  it('engineRef sends a hubHit Find hit (the server refuses one below the floor), never another set’s hub hit', async () => {
    const { engineRef } = await import('./genotypeModel');
    const legacy = { setId: 'browser:variants-find', hitId: 'find:x', stateSpec: { kind: 'sv', t: 'I', length: 1 } };
    const sv = { kind: 'sv', id: 'I:500:40', datasetId: 'A', chrom: 'chrT', label: 'INS 40', hubHit: legacy } as never;
    expect(engineRef({ kind: 'sv', key: 'k', label: 'INS 40', ref: sv } as never).hit).toEqual(legacy);
    const other = { kind: 'sv', id: 'I:500:40', datasetId: 'A', chrom: 'chrT', label: 'INS 40', hubHit: { setId: 'browser:sv', stateSpec: {} } } as never;
    expect(engineRef({ kind: 'sv', key: 'k', label: 'INS 40', ref: other } as never).hit).toBeUndefined();
  });
});

describe('Codex audit 63 G5 #11: the opener’s focus goes with the lens; the focus’s hit wins the upgrade', () => {
  it('another variant focused: opening the lens with a replacement row ref keeps that ref; a bare tick takes the pooled hit', async () => {
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { openVariantsLens } = await import('../insertion/insertionLensTarget');
    const { handOffQuantify } = await import('./compare/compareHandoffs');
    const before = useBrowserStore.getState();
    const pooledHit = { setId: 'browser:variants-find', hitId: 'find:rep', typeId: 'var.sv', chrom: 'chr1', start: 100, end: 120, anchor: 100, datasets: ['A'], label: 'rep', stateSpec: { kind: 'sv', byDataset: { A: { kind: 'sv', t: 'I', length: 300 } } } };
    const rep = { ...svFeatureRef({ t: 'I', ref: 100, len: 30, end: 120, ref_len: 20, alt_len: 30 } as never, 'A', 'chr1'), pooledHit } as VariantRef;
    const other = svFeatureRef({ t: 'D', ref: 5000, len: 80 } as never, 'A', 'chr1') as VariantRef;
    useBrowserStore.setState({ panels: [{ id: 'v', contentType: 'variants', variants: { focus: other } }], selectedFeatures: [] } as never);
    openVariantsLens({ datasetId: 'A', chrom: 'chr1', pos: 100, ref: 100, len: 30, tolerance: 20, lenMin: 24, flank: 500 } as never, 'reads', rep);
    const focus = (useBrowserStore.getState().panels.find(p => p.contentType === 'variants') as { variants: { focus: unknown } }).variants.focus;
    expect(focus).toEqual(rep);
    const bare = { ...(rep as object) } as FeatureRef & { pooledHit?: unknown };
    delete bare.pooledHit;
    useBrowserStore.setState({ selectedFeatures: [bare] } as never);
    handOffQuantify(rep);
    const sel = useBrowserStore.getState().selectedFeatures as Array<{ hubHit?: { setId?: string } }>;
    expect(sel[0].hubHit?.setId).toBe('browser:variants-find');
    useBrowserStore.setState(before, true);
  });
});

describe('Codex audit 63 G5 #12: an insertion id without bases is ticked per dataset', () => {
  it("B's tick never removes A's; A's tick never shows in B's channel", async () => {
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { selectSnp, tickedIn, variantsPanelState } = await import('./variantsState');
    const before = useBrowserStore.getState();
    useBrowserStore.setState({ chrom: 'chr1', panels: [{ id: 'v', contentType: 'variants', variants: { tab: 'find' } }] } as never);
    const id = '99:ins:ref/+1';
    selectSnp(id, false, 'chr1', 'A');
    let st = variantsPanelState() as { selectedIn?: Record<string, string[]> };
    expect(st.selectedIn?.[id]).toEqual(['A']);
    expect([tickedIn(st, id, 'A'), tickedIn(st, id, 'B')]).toEqual([true, false]);
    selectSnp(id, true, 'chr1', 'B');
    st = variantsPanelState() as never;
    expect(st.selectedIn?.[id]).toEqual(['A', 'B']);
    // ctrl-click B again: only B's tick goes
    selectSnp(id, true, 'chr1', 'B');
    st = variantsPanelState() as never;
    expect(st.selectedIn?.[id]).toEqual(['A']);
    expect((variantsPanelState() as { selected?: string[] }).selected).toContain(id);
    // an id with its bases is one call: no per-dataset list
    selectSnp('5:ins:ref/+1:T', true, 'chr1', 'A');
    expect(tickedIn(variantsPanelState() as never, '5:ins:ref/+1:T', 'B')).toBe(true);
    // a later scan of B (the panel's dataset) never migrates A's tick to B's call
    const { useVariantsStore, updateVariantsState } = await import('./variantsState');
    const { scan, snp } = await import('./variantsTestData');
    updateVariantsState({ datasetId: 'B' } as never);
    useVariantsStore.getState().putScan(scan([snp(99, { id: '99:ins:ref/+1:G', kind: 'ins', alleles: ['ref', '+1'], length: 1, inserted: 'G' } as never)],
      { dataset_id: 'B', scan_key: 'g5-12-b', region: { chrom: 'chr1', start: 0, end: 1000 } }));
    expect((variantsPanelState() as { selected?: string[] }).selected).toContain(id);
    expect((variantsPanelState() as { selected?: string[] }).selected).not.toContain('99:ins:ref/+1:G');
    useBrowserStore.setState(before, true);
  });
});

describe('Codex audit 63 G5 #23: an insertion is named between two bases', () => {
  it('snpPosition (SNP Inspect, labels) names an insertion anchor^next, an SNV by its base', async () => {
    const { snpPosition } = await import('./variantsState');
    expect(snpPosition({ pos: 99, kind: 'ins' })).toBe('100^101');
    expect(snpPosition({ pos: 99, kind: 'snv' })).toBe('100');
  });
});

describe('Codex audit 63 G6 #3: a Hide read is another SNP scan identity', () => {
  it('variantScanIdentity (the client scan keys of the primary, pooled and SV scans) changes with the dataset\'s hidden reads', async () => {
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const { variantScanIdentity } = await import('./scanTarget');
    const before = useReadActionsStore.getState().excludedReadIds;
    const s = { ...useBrowserStore.getState(), datasets: [{ id: 'A', path: '/a.bam' }], panels: [{ id: 'pa', contentType: 'dataset', datasetId: 'A', stateKey: 'A' }] } as never;
    const open = variantScanIdentity(s, 'A');
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r1']) } } as never);
    expect(variantScanIdentity(s, 'A')).not.toBe(open);
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    expect(variantScanIdentity(s, 'A')).toBe(open);
    useReadActionsStore.setState({ excludedReadIds: before } as never);
  });
});

describe('Codex audit 63 G6 #1: the SV list and Find read hidden reads and every pooled subset', () => {
  it('svsInView sends the dataset\'s hidden reads', async () => {
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const shared = await import('../../api/sharedFetch');
    const spy = vi.spyOn(shared, 'fetchJson').mockResolvedValue({ clusters: [], n_reads: 0, min_len: 50 } as never);
    const { svsInView } = await import('./api');
    useBrowserStore.setState({ datasets: [{ id: 'A' }], panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A' }] } as never);
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r1']) } } as never);
    await svsInView({ datasetId: 'A', chrom: 'chr1', start: 0, end: 10 }, 50, false);
    expect(JSON.parse(String((spy.mock.calls.at(-1)![1] as RequestInit).body)).hidden_read_ids).toEqual(['r1']);
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    spy.mockRestore();
  });
});
