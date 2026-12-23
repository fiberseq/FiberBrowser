/**
 * Codex round 3 (3.2.1 Variants): identity that does not depend on the pool, insertion alleles kept apart by their
 * bases through selection and Genotype, and the footer's Compare › on the selected variant itself.
 *
 * - The pool cases of the shared golden (`pool_changes`, tests/fixtures/variants/variant_identity_golden.json; the
 *   Python twin reads the same in tests/test_variants_cx3_identity.py).
 * - A saved focus or tick resolves alias first (its exact source, dataset and id), then by key, then through an older
 *   key only when exactly one row fits: A alone → add B → leave only B; an older unsuffixed focus after its row gains
 *   `|+T`.
 * - +T in A and +G in B: ticking one never ticks the other; Genotype sends their bases and keeps them two inputs.
 * - The footer's Compare › focuses the selected variant (full identity: kind, source, dataset, chromosome, id).
 */
import '../testSetup';
import fs from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { groupVariants, type FindRow, type MatchOptions, type VariantRecord } from './variantIdentity';
import { refIsRow, rowRef, type PoolDataset } from './findModel';
import { compareSelection, rowSelected, toggleRow } from './findActions';
import { resolveFindRow } from './inspect/inspectModel';
import { describeSnp, engineRef, genotypeInputs } from './genotypeModel';
import { svFeatureIs, svFeatureRef } from './svFeatures';
import { normalizeVariantsState, VARIANTS_PANEL, type VariantRef } from './variantsState';
import { compareAliasIdentity } from './compare/compareModel';

const ROOT = path.resolve(__dirname, '../../../../..');
const GOLDEN = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/variants/variant_identity_golden.json'), 'utf8')) as {
  pool_changes: Array<{ label: string; options: Partial<MatchOptions> | null; records: VariantRecord[];
    pools: Array<{ datasets: string[]; expect: Array<{ variantKey: string; ids: string[] }> }> }>;
};

const grouped = (recs: VariantRecord[], o: Partial<MatchOptions> | null) =>
  groupVariants(recs, o ?? undefined).map(g => ({ variantKey: g.variantKey, ids: g.records.map(r => r.id) }));

describe('keys do not depend on the pool (Codex r3 HIGH 1, shared golden)', () => {
  for (const c of GOLDEN.pool_changes) {
    it(c.label, () => {
      for (const pool of c.pools) {
        const recs = c.records.filter(r => pool.datasets.includes(String(r.dataset)));
        expect(grouped(recs, c.options), pool.datasets.join('+')).toEqual(pool.expect);
        expect(grouped([...recs].reverse(), c.options), pool.datasets.join('+')).toEqual(pool.expect);
      }
    });
  }
});

// ── Find rows as the server lists them (services/variant_find.py) ─────────────────────────────────────────────────

function rowsOf(records: VariantRecord[], options?: Partial<MatchOptions>): FindRow[] {
  return groupVariants(records, options).map(g => ({
    variantKey: g.variantKey, kind: g.kind, chrom: g.chrom, start: g.start, end: g.end, length: g.length, matched: g.matched,
    seen_as: [...new Set(g.records.map(r => r.source))],
    aliases: g.records.map(r => ({ source: r.source, id: r.id ?? null, dataset: r.dataset ?? null, ...(r.alias ?? {}) })),
    findKinds: ['indels', 'insertions', ...(g.records.some(r => r.source === 'diff') ? ['differences' as const] : [])] as FindRow['findKinds'],
    cells: Object.fromEntries(g.records.filter(r => r.dataset).map(r => [r.dataset!, {
      [r.source]: { carriers: 12, n: 24, from: 'test', ...(r.source === 'snp' ? { alleles: ['ref', '+1'], alt: '+1', variant_kind: 'ins', length: 1 } : {}) },
    }])),
  }));
}

const diff = (ds: string, id: string, inserted?: string): VariantRecord => ({
  source: 'diff', chrom: 'chr1', kind: 'ins', start: 100, end: 100, length: 1, id, dataset: ds, ...(inserted ? { inserted } : {}),
  alias: { datasetId: ds, hap: null, id, lift_key: `lift-${ds}`, ref_bp: 0, alt_bp: 1 },
});
const lifted = (...ids: string[]): PoolDataset[] => ids.map(id => ({ id, label: id, kind: 'lifted' }));

describe('a saved focus or tick follows its own variant when the pool changes (Codex r3 HIGH 1)', () => {
  const a = diff('A', 'A-d1'), b = diff('B', 'B-d1');

  it('A alone → add B → leave only B: A\'s focus is A\'s row, then no row (never B\'s)', () => {
    const [rowA] = rowsOf([a]);
    const focus = rowRef(rowA, lifted('A'));
    // a session round trip keeps the ref whole (its exact aliases included)
    const saved = normalizeVariantsState(JSON.parse(JSON.stringify({ focus }))).focus as VariantRef;
    for (const f of [focus, saved]) {
      const both = rowsOf([a, b]);
      const hit = resolveFindRow(both, f);
      expect(hit.row?.aliases.map(x => x.dataset)).toEqual(['A']);
      expect(both.map(r => refIsRow(f, r, lifted('A', 'B'), svFeatureIs))).toEqual(both.map(r => r.aliases[0].dataset === 'A'));
      const onlyB = rowsOf([b]);
      expect(resolveFindRow(onlyB, f).row).toBeNull();
      expect(refIsRow(f, onlyB[0], lifted('B'), svFeatureIs)).toBe(false);
    }
  });

  it('two lifted datasets\' differences of one id are two selection entries', async () => {
    const { featureKey } = await import('../../stores/featureStore');
    const rows = rowsOf([diff('A', 'MAT:x:1-1:insertion'), diff('B', 'MAT:x:1-1:insertion')]);
    const [ra, rb] = rows.map(r => rowRef(r, lifted('A', 'B')));
    expect(featureKey(ra)).not.toBe(featureKey(rb));
    expect(rows.map(r => rowSelected(r, lifted('A', 'B'), [ra], [], rows))).toEqual([true, false]);
  });

  it('a tick of A is not a tick of B (the selection by exact alias)', () => {
    const [rowA] = rowsOf([a]);
    const ref = rowRef(rowA, lifted('A'));
    const both = rowsOf([a, b]);
    expect(both.map(r => rowSelected(r, lifted('A', 'B'), [ref], []))).toEqual(both.map(r => r.aliases[0].dataset === 'A'));
    expect(rowSelected(rowsOf([b])[0], lifted('B'), [ref], [])).toBe(false);
  });

  it('an older unsuffixed focus finds its row once the row gains |+T, and none when +T and +G both fit', () => {
    const legacy = { kind: 'var-diff', source: 'browser:variants-find', id: 'chr1|ins|100|1', chrom: 'chr1', start: 100, end: 100,
      variantKey: 'chr1|ins|100|1' } as VariantRef;
    const t = rowsOf([diff('A', 'A-d1', 'T')]);
    expect(t[0].variantKey).toBe('chr1|ins|100|1|+T');
    expect(resolveFindRow(t, legacy).row).toBe(t[0]);
    expect(refIsRow(legacy, t[0], lifted('A'), svFeatureIs)).toBe(true);
    const tg = rowsOf([diff('A', 'A-d1', 'T'), diff('B', 'B-d1', 'G')]);
    expect(resolveFindRow(tg, legacy).row).toBeNull();
    // (refIsRow takes the listed rows: an older key fits a row only when it fits no other)
    expect(tg.map(r => refIsRow(legacy, r, lifted('A', 'B'), svFeatureIs, tg))).toEqual([false, false]);
  });

  it('a row that split since: the ref is the part holding the record it names, whichever row is listed first', () => {
    const [merged] = rowsOf([diff('A', 'A-d1', 'T'), diff('B', 'B-d1', 'T')]);
    expect(merged.aliases.map(a => a.dataset)).toEqual(['A', 'B']);
    const ref = rowRef(merged, lifted('B', 'A'));           // B first in the pool: the ref names B's record
    expect([ref.datasetId, ref.id]).toEqual(['B', 'B-d1']);
    const split = rowsOf([diff('A', 'A-d1', 'T'), diff('B', 'B-d1', 'G')]);
    for (const order of [split, [...split].reverse()]) {
      expect(resolveFindRow(order, ref).row?.aliases.map(a => a.dataset)).toEqual(['B']);
      expect(order.map(r => refIsRow(ref, r, lifted('A', 'B'), svFeatureIs, order))).toEqual(order.map(r => r.aliases[0].dataset === 'B'));
    }
  });

  it('a haplotype focus saved apart (|@L:MAT) resolves to the row the graph\'s bases joined it into (final fix, HG002 +3 bp)', () => {
    const hap = (h: string): VariantRecord => ({ ...diff('L', `L-${h}`), hap: h, alias: { datasetId: 'L', hap: h, id: `L-${h}`, lift_key: 'lift-L', ref_bp: 0, alt_bp: 1 } });
    const apart = rowsOf([hap('MAT'), hap('PAT')]);
    expect(apart.map(r => r.variantKey).sort()).toEqual(['chr1|ins|100|1|@L:MAT', 'chr1|ins|100|1|@L:PAT']);
    const ref = rowRef(apart.find(r => r.variantKey.endsWith(':MAT'))!, lifted('L'));
    const graph: VariantRecord = { source: 'graph', chrom: 'chr1', kind: 'ins', start: 100, end: 100, length: 1, id: 'ins:t:99-100:x', dataset: null, inserted: 'T',
      alias: { id: 'ins:t:99-100:x' } };
    const joined = rowsOf([{ ...hap('MAT'), inserted: 'T' }, { ...hap('PAT'), inserted: 'T' }, graph]);
    expect(joined.map(r => r.variantKey)).toEqual(['chr1|ins|100|1|+T']);
    expect(resolveFindRow(joined, ref).row).toBe(joined[0]);
  });

  it('an older key scoped to a dataset (|@A) migrates to A\'s row only', () => {
    const old = { kind: 'var-diff', source: 'browser:variants-find', id: 'chr1|ins|100|1|@A', chrom: 'chr1', start: 100, end: 100,
      variantKey: 'chr1|ins|100|1|@A' } as VariantRef;
    const rows = rowsOf([diff('A', 'A-d1', 'T'), diff('B', 'B-d1', 'G')]);
    expect(resolveFindRow(rows, old).row?.aliases[0].dataset).toBe('A');
  });
});

// ── +T in A, +G in B ────────────────────────────────────────────────────────────────────────────────────────────

const native = (...ids: string[]): PoolDataset[] => ids.map(id => ({ id, label: id, kind: 'native' }));
const snpRec = (ds: string, inserted: string | null, id: string): VariantRecord => ({
  source: 'snp', chrom: 'chr1', kind: 'ins', start: 9000, end: 9000, length: 1, id, dataset: ds, ...(inserted ? { inserted } : {}),
  alias: { datasetId: ds, scan_key: `scan-${ds}`, id },
});

describe('+T in A and +G in B stay two variants in the selection (Codex r3 HIGH 2)', () => {
  const POOL = native('A', 'B');
  for (const [label, idT, idG] of [
    ['ids with their bases', '9000:ins:ref/+1:T', '9000:ins:ref/+1:G'],
    ['3.2.0 ids (length only, the same in both)', '9000:ins:ref/+1', '9000:ins:ref/+1'],
  ] as const) {
    it(`ticking +T does not tick +G (${label})`, () => {
      const rows = rowsOf([snpRec('A', 'T', idT), snpRec('B', 'G', idG)]);
      const t = rows.find(r => r.variantKey.endsWith('+T'))!, g = rows.find(r => r.variantKey.endsWith('+G'))!;
      const ref = rowRef(t, POOL);
      expect(rowSelected(t, POOL, [ref], [idT])).toBe(true);
      expect(rowSelected(g, POOL, [ref], [idT])).toBe(false);
    });
  }

  it('two unknown-base rows (separate) share a 3.2.0 id: a tick of one is not a tick of the other', () => {
    const rows = rowsOf([snpRec('A', null, '9000:ins:ref/+1'), snpRec('B', null, '9000:ins:ref/+1')]);
    expect(rows.map(r => r.variantKey)).toEqual(['chr1|ins|9000|1|@A', 'chr1|ins|9000|1|@B']);
    const ref = rowRef(rows[0], POOL);
    expect(rows.map(r => rowSelected(r, POOL, [ref], ['9000:ins:ref/+1']))).toEqual([true, false]);
  });

  it('a SNP ticked only in the SNP channel (no ref) still ticks its rows (3.2.0)', () => {
    const rows = rowsOf([snpRec('A', 'T', '9000:ins:ref/+1:T'), snpRec('B', 'G', '9000:ins:ref/+1:G')]);
    expect(rows.map(r => rowSelected(r, POOL, [], ['9000:ins:ref/+1:T']))).toEqual([false, true]);   // (+G sorts first)
  });

  it('the row\'s ref carries the bases into its per-read state', () => {
    const rows = rowsOf([snpRec('A', 'T', '9000:ins:ref/+1:T')]);
    const ref = rowRef(rows[0], native('A'));
    expect((ref.hubHit as { stateSpec?: Record<string, unknown> }).stateSpec).toMatchObject({ kind: 'snp', variantKind: 'ins', inserted: 'T' });
  });
});

describe('Genotype: +T and +G are two inputs, with their bases (Codex r3 HIGH 2)', () => {
  const POOL = native('A', 'B');
  const describe_ = (id: string) => describeSnp(id, []);

  it('two inputs, each sending its bases to the engine', () => {
    const rows = rowsOf([snpRec('A', 'T', '9000:ins:ref/+1:T'), snpRec('B', 'G', '9000:ins:ref/+1:G')]);
    const refs = rows.map(r => rowRef(r, POOL)) as FeatureRef[];
    const inputs = genotypeInputs(refs, [], describe_);
    expect(new Set(inputs.map(i => i.key)).size).toBe(2);
    const sent = inputs.map(i => (engineRef(i).snp as Record<string, unknown>).inserted).sort();
    expect(sent).toEqual(['G', 'T']);
    // the chips say which is which
    expect(new Set(inputs.map(i => i.label)).size).toBe(2);
    expect(describe_('9000:ins:ref/+1:T')).toContain('+T');
  });

  it('the same SNP id ticked in two datasets is one input (one column; an id without bases is read by anchor and length in each dataset)', () => {
    const rows = rowsOf([snpRec('A', null, '9000:ins:ref/+1'), snpRec('B', null, '9000:ins:ref/+1')]);
    const refs = rows.map(r => rowRef(r, POOL)) as FeatureRef[];
    expect(genotypeInputs(refs, ['9000:ins:ref/+1'], describe_).map(i => i.snpId)).toEqual(['9000:ins:ref/+1']);
  });

  it('a 3.2.0 id (no bases) sends none: the engine reads it by length', () => {
    const [input] = genotypeInputs([], ['9000:ins:ref/+1'], describe_);
    expect((engineRef(input).snp as Record<string, unknown>).inserted ?? null).toBeNull();
  });
});

// ── the footer's Compare › ──────────────────────────────────────────────────────────────────────────────────────

describe('the footer\'s Compare › measures the selected variant (Codex r3 MED)', () => {
  const pool = native('ds1', 'ds2');
  const setStore = (focus: VariantRef | undefined, selected: FeatureRef[]) => useBrowserStore.setState({
    panels: [{ id: 'variants-1', contentType: VARIANTS_PANEL, variants: { tab: 'find', ...(focus ? { focus } : {}) } } as never],
    selectedFeatures: selected,
  });
  const focusNow = () => useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_PANEL)!.variants!.focus as VariantRef | undefined;
  let saved: ReturnType<typeof useBrowserStore.getState>;
  beforeEach(() => { saved = useBrowserStore.getState(); });
  afterEach(() => { useBrowserStore.setState(saved, true); });

  it('B selected, A focused with the same local id, B not in the rows: B is focused', () => {
    const a = svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'ds1', 'chr1') as VariantRef;
    const b = svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'ds2', 'chr1') as VariantRef;
    setStore(a, [b]);
    compareSelection([], pool);
    expect(focusNow()?.datasetId).toBe('ds2');
  });

  it('the same id on another chromosome is another variant', () => {
    const a = svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'ds1', 'chr1') as VariantRef;
    const other = svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'ds1', 'chr2') as VariantRef;
    setStore(a, [other]);
    compareSelection([], pool);
    expect(focusNow()?.chrom).toBe('chr2');
  });

  it('B selected in a row whose first alias is A: B is focused, with the row\'s aliases bound to it', () => {
    const row = {
      variantKey: 'chr1|ins|1000|100', kind: 'ins', chrom: 'chr1', start: 1000, end: 1000, length: 100, matched: true, seen_as: ['sv'],
      aliases: [{ source: 'sv', id: 'I:1000:100', dataset: 'ds1', datasetId: 'ds1', t: 'I', ref: 1000, len: 100, end: 1000 },
        { source: 'sv', id: 'I:1003:98', dataset: 'ds2', datasetId: 'ds2', t: 'I', ref: 1003, len: 98, end: 1003 }],
      findKinds: ['svs', 'insertions'], cells: {},
    } as unknown as FindRow;
    const b = svFeatureRef({ t: 'I', ref: 1003, len: 98 }, 'ds2', 'chr1') as VariantRef;
    setStore(undefined, [b]);
    compareSelection([row], pool);
    const f = focusNow()!;
    expect([f.datasetId, f.id]).toEqual(['ds2', 'I:1003:98']);
    const compare = useBrowserStore.getState().panels[0].variants!.compare as { aliasesFor?: string; aliases?: unknown[] };
    expect(compare.aliasesFor).toBe(compareAliasIdentity(f));
    expect(compare.aliases).toHaveLength(2);
  });

  it('Codex audit 63 G5 #22: only a merged SNP row selected: the footer compares through its lift alias, as the row menu', () => {
    const target = { target_id: 'MAT:7', revision: 1, target_type: 'geometry', chrom: 'chr1', ref_start: 200, ref_end: 200, alt_bp: 1 };
    const row = {
      variantKey: 'chr1|ins|200|1|+T', kind: 'ins', chrom: 'chr1', start: 200, end: 200, length: 1, matched: true, seen_as: ['snp', 'diff'],
      aliases: [{ source: 'snp', id: '199:ins:ref/+1:T', dataset: 'ds1', scan_key: 'k' }, { source: 'diff', id: 'MAT:7', dataset: 'L', target }],
      findKinds: ['snps', 'insertions'], cells: {},
    } as unknown as FindRow;
    const both = [...pool, { id: 'L', label: 'L', kind: 'lifted', colour: null }] as never;
    const snp = rowRef(row, both) as VariantRef;
    expect(snp.kind).toBe('var-snp');
    setStore(undefined, [snp as FeatureRef]);
    compareSelection([row], both);
    const compare = useBrowserStore.getState().panels[0].variants!.compare as { aliases?: Array<{ dataset: string; target?: unknown }> };
    expect(compare.aliases?.find(a => a.dataset === 'L')?.target).toEqual(target);
  });

  it('Codex audit 63 G6 #18: a SNP ticked only in the channel: the footer compares through its Find row, as the row menu', () => {
    const target = { target_id: 'MAT:7', revision: 1, target_type: 'geometry', chrom: 'chr1', ref_start: 200, ref_end: 200, alt_bp: 1 };
    const row = {
      variantKey: 'chr1|ins|200|1|+T', kind: 'ins', chrom: 'chr1', start: 200, end: 200, length: 1, matched: true, seen_as: ['snp', 'diff'],
      aliases: [{ source: 'snp', id: '199:ins:ref/+1:T', dataset: 'ds1', scan_key: 'k' }, { source: 'diff', id: 'MAT:7', dataset: 'L', target }],
      findKinds: ['snps', 'insertions'], cells: {},
    } as unknown as FindRow;
    const both = [...pool, { id: 'L', label: 'L', kind: 'lifted', colour: null }] as never;
    setStore(undefined, []);
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => ({ ...p, variants: { ...(p.variants ?? {}), selected: ['199:ins:ref/+1:T'] } })) }) as never);
    compareSelection([row], both);
    const compare = useBrowserStore.getState().panels[0].variants!.compare as { aliases?: Array<{ dataset: string; target?: unknown }> };
    expect(compare.aliases?.find(a => a.dataset === 'L')?.target).toEqual(target);
  });

  it('Codex audit 63 G7 #12: a channel tick of an id without bases in B compares B\'s row, never A\'s first one', () => {
    const rowOf = (ds: string, target: Record<string, unknown>) => ({
      variantKey: `chr1|ins|200|1|${ds}`, kind: 'ins', chrom: 'chr1', start: 200, end: 200, length: 1, matched: true, seen_as: ['snp', 'diff'],
      aliases: [{ source: 'snp', id: '199:ins:ref/+1', dataset: ds, scan_key: 'k' }, { source: 'diff', id: String(target.target_id), dataset: 'L', target }],
      findKinds: ['snps', 'insertions'], cells: {},
    }) as unknown as FindRow;
    const tA = { target_id: 'MAT:A', revision: 1, target_type: 'geometry', chrom: 'chr1', ref_start: 200, ref_end: 200, alt_bp: 1 };
    const tB = { ...tA, target_id: 'MAT:B' };
    const both = [...native('ds1', 'ds2'), { id: 'L', label: 'L', kind: 'lifted', colour: null }] as never;
    setStore(undefined, []);
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => ({ ...p, variants: { ...(p.variants ?? {}), selected: ['199:ins:ref/+1'],
      selectedOn: { '199:ins:ref/+1': ['chr1'] }, selectedIn: { '199:ins:ref/+1': ['ds2'] } } })) }) as never);
    compareSelection([rowOf('ds1', tA), rowOf('ds2', tB)], both);
    const compare = useBrowserStore.getState().panels[0].variants!.compare as { aliases?: Array<{ dataset: string; target?: { target_id: string } }> };
    expect(compare.aliases?.find(a => a.dataset === 'L')?.target?.target_id).toBe('MAT:B');
  });

  it('toggleRow on +T leaves +G unticked through the store (the SNP selection included)', () => {
    const POOL = native('A', 'B');
    const rows = rowsOf([snpRec('A', 'T', '9000:ins:ref/+1'), snpRec('B', 'G', '9000:ins:ref/+1')]);
    setStore(undefined, []);
    const t = rows.find(r => r.variantKey.endsWith('+T'))!, g = rows.find(r => r.variantKey.endsWith('+G'))!;
    toggleRow(t, POOL);
    const st = useBrowserStore.getState();
    const snpIds = st.panels[0].variants!.selected ?? [];
    expect(rowSelected(t, POOL, st.selectedFeatures as VariantRef[], snpIds)).toBe(true);
    expect(rowSelected(g, POOL, st.selectedFeatures as VariantRef[], snpIds)).toBe(false);
  });
});

// ── after review: the shared-id rule, the focus kept, sessions, older SNP ticks ───────────────────────────────────

describe('follow-ups (Codex r3, reviewed)', () => {
  let saved: ReturnType<typeof useBrowserStore.getState>;
  beforeEach(() => { saved = useBrowserStore.getState(); });
  afterEach(() => { useBrowserStore.setState(saved, true); });
  const setStore = (variants: Record<string, unknown>, selected: FeatureRef[] = []) => useBrowserStore.setState({
    panels: [{ id: 'variants-1', contentType: VARIANTS_PANEL, variants } as never], selectedFeatures: selected,
  });

  it('a SNV id is one variant in every dataset: a channel tick still ticks another dataset\'s row of it (3.2.0)', () => {
    const POOL = native('A', 'B');
    const snv = (ds: string): FindRow => ({
      variantKey: `chr1|snv|500-501|1|C/T@${ds}`, kind: 'snv', chrom: 'chr1', start: 500, end: 501, length: 1, matched: false, seen_as: ['snp'],
      aliases: [{ source: 'snp', id: '500:snv:C/T', dataset: ds, scan_key: `k-${ds}` }], findKinds: ['snps'],
      cells: { [ds]: { snp: { carriers: 5, n: 20, from: 't', alleles: ['C', 'T'], alt: 'T', variant_kind: 'snv', length: 1 } } },
    });
    const [a, b] = [snv('A'), snv('B')];
    const refA = rowRef(a, POOL);
    expect([a, b].map(r => rowSelected(r, POOL, [refA], ['500:snv:C/T'], [a, b]))).toEqual([true, true]);
  });

  it('footer Compare on the focused variant keeps the focus object (a restored ref lacks its replacement shape)', async () => {
    await import('../../plugins/builtinPanels');
    const focus = { ...svFeatureRef({ t: 'I', ref: 1000, len: 100, ref_len: 18, alt_len: 118, end: 1018 }, 'ds1', 'chr1'), variantKey: 'k' } as VariantRef;
    expect(focus.svShape).toBeTruthy();
    const restored = { kind: focus.kind, source: focus.source, id: focus.id, datasetId: focus.datasetId, chrom: focus.chrom } as VariantRef;
    setStore({ tab: 'find', focus }, [restored]);
    compareSelection([], native('ds1'));
    const f = useBrowserStore.getState().panels[0].variants!.focus as VariantRef;
    expect(f.svShape).toEqual(focus.svShape);
  });

  it('a session keeps a selected variant ref\'s key, records and shape (normalizeFeatureRefs)', async () => {
    await import('../../plugins/builtinPanels');
    const { normalizeFeatureRefs } = await import('../../stores/featureStore');
    const row = {
      variantKey: 'chr1|ins|1000|100', kind: 'ins', chrom: 'chr1', start: 1000, end: 1000, length: 100, matched: true, seen_as: ['sv'],
      aliases: [{ source: 'sv', id: 'I:1000:100', dataset: 'ds1', t: 'I', ref: 1000, len: 100, end: 1018, ref_len: 18, alt_len: 118 }],
      findKinds: ['svs'], cells: {},
    } as unknown as FindRow;
    const ref = rowRef(row, native('ds1'));
    const [back] = normalizeFeatureRefs(JSON.parse(JSON.stringify([ref]))) as VariantRef[];
    expect(back.variantKey).toBe('chr1|ins|1000|100');
    expect(back.aliases).toEqual([{ source: 'sv', dataset: 'ds1', id: 'I:1000:100' }]);
    expect(back.svShape).toEqual(ref.svShape);
  });

  it('a saved 3.2.0 insertion tick becomes the call\'s id when its scan lands: unique only, its own dataset only', async () => {
    const { useVariantsStore } = await import('./variantsState');
    const { migrateSnpIds } = await import('./variantRefIdentity');
    const scan = (ds: string, ids: string[]) => ({ scan_key: `k-${ds}-${ids.join()}`, dataset_id: ds, region: { chrom: 'chr1', start: 0, end: 20_000 },
      snps: ids.map(id => ({ id })) }) as never;
    expect(migrateSnpIds(['9000:ins:ref/+1', '500:snv:C/T'], [{ id: '9000:ins:ref/+1:T' }, { id: '500:snv:C/T' }]))
      .toEqual(['9000:ins:ref/+1:T', '500:snv:C/T']);
    expect(migrateSnpIds(['9000:ins:ref/+1'], [{ id: '9000:ins:ref/+1' }])).toBeNull();          // the call kept a 3.2.0 id
    expect(migrateSnpIds(['9000:ins:ref/+1:G'], [{ id: '9000:ins:ref/+1:T' }])).toBeNull();      // bases never rewritten
    setStore({ tab: 'find', datasetId: 'A', selected: ['9000:ins:ref/+1'] });
    useVariantsStore.getState().putScan(scan('B', ['9000:ins:ref/+1:G']));                      // another dataset's scan
    expect(useBrowserStore.getState().panels[0].variants!.selected).toEqual(['9000:ins:ref/+1']);
    useVariantsStore.getState().putScan(scan('A', ['9000:ins:ref/+1:T']));
    expect(useBrowserStore.getState().panels[0].variants!.selected).toEqual(['9000:ins:ref/+1:T']);
  });
});
