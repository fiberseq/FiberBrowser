/**
 * Codex audit 63, track D, the Python group's UI half (tests/test_variants_audit63_python.py is the Python side):
 *
 * - D-21: Find's cell choice is one contract: cellView here and BrowserClient._find_cell read the same golden
 *   (tests/fixtures/variants/variant_identity_golden.json "cell_order").
 * - D-8: the Variants state the notebook reads carries the read filters every Variants request sends (read_query).
 */
import '../testSetup';
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { cellView, type PoolDataset } from './findModel';
import type { FindRow } from './variantIdentity';
import { variantsSnapshot } from './variantsParity';
import { useBrowserStore } from '../../stores/browserStore';
import { signalFilterParams } from '../../utils/signalFilters';

const ROOT = path.resolve(__dirname, '../../../../..');
const GOLDEN = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/variants/variant_identity_golden.json'), 'utf8')) as {
  cell_order: { cases: Array<{ name: string; pool_kind: PoolDataset['kind']; row: { kind: string; seen_as: string[] };
    cell: Record<string, unknown>; expect: { source: string | null; stat: string | null; carriers: number | null;
      minor: number | null; n: number | null; share: number | null; status: string } }> };
};

describe("Find's cell choice is shared with Python (audit 63 D-21)", () => {
  for (const c of GOLDEN.cell_order.cases) {
    it(c.name, () => {
      const row = { variantKey: 'k', chrom: 'chr1', start: 1, end: 2, length: 1, matched: false, aliases: [], findKinds: [],
        ...c.row, cells: { d: c.cell } } as unknown as FindRow;
      const view = cellView(row, { id: 'd', label: 'D', kind: c.pool_kind, colour: null } as PoolDataset);
      if (c.expect.status === 'counted') {
        expect(view.source).toBe(c.expect.source);
        expect(view.n).toBe(c.expect.n);
        expect(view.share).toBeCloseTo(c.expect.share!, 9);
        expect(view.carriers).toBe(c.expect.stat === 'minor_allele' ? c.expect.minor : c.expect.carriers);
        expect(view.title).toContain(c.expect.stat === 'minor_allele' ? 'minor-allele fraction' : 'carrier share');
      } else {
        expect(view.source).toBeUndefined();
        expect(view.status).toBe(c.expect.status);
      }
    });
  }
});

describe('the notebook reads the read filters Variants requests carry (audit 63 D-8)', () => {
  it('variants_state.read_query is the signalFilterUrl query', () => {
    useBrowserStore.setState({ minFootprints: 10, minFpQuality: 150, spanningOnly: true, showDuplicateReads: true });
    const snap = variantsSnapshot();
    expect(snap.read_query).toEqual(Object.fromEntries(signalFilterParams(new URLSearchParams())));
    expect(snap.read_query).toMatchObject({ min_footprints: '10', min_fp_quality: '150', spanning: 'true', include_duplicates: 'true' });
    useBrowserStore.setState({ minFootprints: -1 });
    expect(variantsSnapshot().read_query).toMatchObject({ min_footprints: '-1', hide_uncalled: 'false' });
  });
});

describe('a notebook replacement never leaves the previous selection active (audit 63 D-25)', () => {
  it('a complete SNP FeatureRef (select_variants of a scan_snps row) selects with no browser scan', async () => {
    const { applyFeatureSelectionUpdate } = await import('../hub/selectionParity');
    const { onlyClasses } = await import('../classSelect/actions');
    onlyClasses([{ kind: 'sv', source: 'a', id: 'I:100:50', datasetId: 'a', chrom: 'chr1', start: 100, end: 101 } as never]);
    const hubHit = { setId: 'browser:snp:a:k9', hitId: 'snp:a:chr1:99:ins:ref/+1:T', typeId: 'var.snp', chrom: 'chr1', start: 99, end: 99,
      anchor: 99, hasStates: true, stateSpec: { kind: 'snp', alleles: ['ref', '+1'], alt: '+1', variantKind: 'ins', length: 1, inserted: 'T' },
      datasets: ['a'], label: 'ref/+1 @ 100' };
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ kind: 'var-snp', source: hubHit.setId, id: hubHit.hitId, dataset_id: 'a',
      chrom: 'chr1', start: 99, end: 99, label: hubHit.label, hub_hit: hubHit }] });
    const sel = useBrowserStore.getState().selectedFeatures ?? [];
    expect(sel.map(f => f.kind)).toEqual(['var-snp']);
    expect((sel[0] as { hubHit?: { stateSpec?: unknown } }).hubHit?.stateSpec).toMatchObject({ inserted: 'T', alt: '+1' });
  });

  it('a replacement whose hub hits are all unknown clears the selection', async () => {
    const { applyFeatureSelectionUpdate, selectionSnapshot } = await import('../hub/selectionParity');
    const { onlyClasses } = await import('../classSelect/actions');
    onlyClasses([{ kind: 'sv', source: 'a', id: 'I:100:50', datasetId: 'a', chrom: 'chr1', start: 100, end: 101 } as never]);
    expect((useBrowserStore.getState().selectedFeatures ?? []).map(f => f.id)).toEqual(['I:100:50']);   // (a real selection first)
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ set_id: 'browser:snp:a:never-scanned', hit_id: 'snp:a:chr1:5:snv:A/G' }] });
    expect(useBrowserStore.getState().selectedFeatures ?? []).toEqual([]);
    expect(selectionSnapshot().unresolved).toBe(1);
  });

  it('a non-variant replacement that resolves nothing keeps a footprint-class selection, as 3.2.0 (Codex m2 #14)', async () => {
    const { applyFeatureSelectionUpdate } = await import('../hub/selectionParity');
    const { onlyClasses } = await import('../classSelect/actions');
    onlyClasses([{ kind: 'sv', source: 'a', id: 'I:100:50', datasetId: 'a', chrom: 'chr1', start: 100, end: 101 } as never]);
    const before = (useBrowserStore.getState().selectedFeatures ?? []).map(f => f.id);
    expect(before).toEqual(['I:100:50']);
    // select_classes() naming a footprint class of a hub set not available right now
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ set_id: 'hub:classes:unavailable', hit_id: 'V2' }] });
    expect((useBrowserStore.getState().selectedFeatures ?? []).map(f => f.id)).toEqual(before);
  });

  it('acknowledges a notebook change by its op_id, even one that resolves nothing (Codex m2 #13)', async () => {
    const { applyFeatureSelectionUpdate, selectionSnapshot } = await import('../hub/selectionParity');
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ set_id: 'browser:snp:a:never-scanned', hit_id: 'snp:a:chr1:5:snv:A/G' }], op_id: 'sel1' });
    expect(selectionSnapshot().op).toEqual({ op_id: 'sel1', selected: 0, unresolved: 1 });
    applyFeatureSelectionUpdate({ ops: [{ mode: 'add', refs: [] }], op_id: 'sel2' });
    expect((selectionSnapshot().op as { op_id: string }).op_id).toBe('sel2');
  });

  it('a variant replacement is the SNP channel\'s ticks too: a channel-only tick leaves (Codex m2 #14)', async () => {
    const { applyFeatureSelectionUpdate } = await import('../hub/selectionParity');
    const { updateVariantsState, variantsPanelState } = await import('./variantsState');
    const { openVariantsAt } = await import('./variantsOpeners');
    openVariantsAt({ tab: 'genotype' });
    updateVariantsState({ selected: ['5:snv:A/G'] });                       // ticked in the channel only
    const hubHit = { setId: 'browser:snp:a:k9', hitId: 'snp:a:chr1:99:snv:C/T', typeId: 'var.snp', chrom: 'chr1', start: 99, end: 100,
      anchor: 99, hasStates: true, stateSpec: { kind: 'snp', alleles: ['C', 'T'], alt: 'T', variantKind: 'snv', length: 1 }, datasets: ['a'], label: 'C/T' };
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ kind: 'var-snp', source: hubHit.setId, id: hubHit.hitId, dataset_id: 'a',
      chrom: 'chr1', start: 99, end: 100, label: 'C/T', hub_hit: hubHit }] });
    expect(variantsPanelState()?.selected).toEqual(['99:snv:C/T']);
  });
});

describe('one pool per reference (audit 63 D-14)', () => {
  it("Genotype, Inspect and the notebook pool a panel's own-reference datasets apart from the main genome's", async () => {
    const { openReadDatasets, variantGenome, genotypeReadScope } = await import('./genotypeActions');
    const panel = (id: string, ds: string, genome?: string) => ({ id, contentType: 'dataset', datasetId: ds, subTracks: [{ type: 'reads', visible: true }],
      collapsed: false, linkGroup: 'default', layoutRow: 0, ...(genome ? { genome, viewportOverride: { chrom: 'chr1', start: 500, end: 1500 } } : {}) });
    const ds = (id: string) => ({ id, label: id, data_type: 'bam', paths: [] });
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 2000,
      panels: [panel('p1', 'main'), panel('p2', 'own', 'asm2')] as never, datasets: [ds('main'), ds('own')] as never });
    expect(variantGenome('main')).toBeNull();
    expect(variantGenome('own')).toBe('asm2');
    expect(openReadDatasets()).toEqual(['main']);
    expect(openReadDatasets('asm2')).toEqual(['own']);
    const snap = variantsSnapshot() as { pools: Record<string, { find: string[]; genotype: string[] }>; dataset_genomes: Record<string, string | null> };
    expect(snap.dataset_genomes).toEqual({ main: null, own: 'asm2' });
    expect(snap.pools['']).toEqual({ find: ['main'], genotype: ['main'] });
    // (with the view Genotype reads that pool in: the own-reference panel's, G3 #14)
    expect(snap.pools.asm2).toEqual({ find: ['own'], genotype: ['own'], view: { chrom: 'chr1', start: 500, end: 1500 } });
    expect(genotypeReadScope(['own'], 'asm2')).toMatchObject({ genome: 'asm2' });
  });

  it('G8 #1: Genotype and Compare keep a pooled panel\'s Keep only on another chromosome (as Find and Python)', async () => {
    const { genotypeReadScope } = await import('./genotypeActions');
    const panel = (id: string, ds: string, chrom: string) => ({ id, contentType: 'dataset', datasetId: ds, subTracks: [{ type: 'reads', visible: true }],
      collapsed: false, linkGroup: null, layoutRow: 0, viewportOverride: { chrom, start: 100, end: 900 } });
    const ds = (id: string) => ({ id, label: id, data_type: 'bam', paths: [] });
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 2000, filteredReadIds: { b: new Set<string>() },
      panels: [panel('pa', 'a', 'chr1'), panel('pb', 'b', 'chr2')] as never, datasets: [ds('a'), ds('b')] as never });
    expect(genotypeReadScope(['a', 'b']).readIds).toEqual({ b: [] });
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });
});

describe('Codex audit 63 G3 #20: empty and raw-graph replacements, and acknowledgements of several notebooks', () => {
  it("select_variants([]) clears a channel-only tick; a raw graph hit replacement clears the selection", async () => {
    const { applyFeatureSelectionUpdate } = await import('../hub/selectionParity');
    const { updateVariantsState, variantsPanelState } = await import('./variantsState');
    const { openVariantsAt } = await import('./variantsOpeners');
    const { onlyClasses } = await import('../classSelect/actions');
    openVariantsAt({ tab: 'genotype' });
    updateVariantsState({ selected: ['5:snv:A/G'] });
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [], variants: true });
    expect(variantsPanelState()?.selected ?? []).toEqual([]);
    onlyClasses([{ kind: 'sv', source: 'a', id: 'I:100:50', datasetId: 'a', chrom: 'chr1', start: 100, end: 101 } as never]);
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ set_id: 'browser:graph:R:{}:T', hit_id: 'ins:T:1-2:abc' }] });
    expect(useBrowserStore.getState().selectedFeatures ?? []).toEqual([]);
  });

  it('keeps the recent acknowledgements, not only the last', async () => {
    const { applyFeatureSelectionUpdate, selectionSnapshot } = await import('../hub/selectionParity');
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [], op_id: 'first', variants: true });
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [], op_id: 'second', variants: true });
    const ids = (selectionSnapshot().ops as Array<{ op_id: string }>).map(o => o.op_id);
    expect(ids).toContain('first');
    expect(ids).toContain('second');
  });
});
