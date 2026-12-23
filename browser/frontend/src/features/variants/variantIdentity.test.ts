/**
 * The TS twin of services/variant_identity.py against the shared golden (tests/fixtures/variants/variant_identity_golden.json,
 * also read by tests/test_variant_identity.py): keys, length buckets, the matching rules and grouping.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  DEFAULT_EVIDENCE_POLICY, MATCH_DEFAULTS, canonicalChrom, cellHasCounts, groupVariants, lengthBucket, normalizeEvidencePolicy,
  parseSnpId, sameVariant, snpIdsCompatible, variantKey, type MatchOptions, type ParsedSnpId, type VariantRecord,
} from './variantIdentity';

const ROOT = path.resolve(__dirname, '../../../../..');
const GOLDEN = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/variants/variant_identity_golden.json'), 'utf8')) as {
  defaults: MatchOptions;
  keys: Array<{ args: [string, string, number, number | null, number | null, (string[] | null)?, (string | null)?]; key: string }>;
  buckets: Array<[number, string]>;
  matches: Array<{ label: string; a: VariantRecord; b: VariantRecord; options?: Partial<MatchOptions>; same: boolean }>;
  groups: { records: VariantRecord[]; expect: Array<{ variantKey: string; matched: boolean; ids: string[] }> };
  groups_insertions: Array<{ label: string; options: Partial<MatchOptions> | null; records: VariantRecord[];
    expect: Array<{ variantKey: string; matched: boolean; ids: string[] }> }>;
  cross_source: { records: VariantRecord[]; expect: Array<{ variantKey: string; matched: boolean; ids: string[] }> };
  snp_ids: Array<{ id: string; parsed: ParsedSnpId | null }>;
};

describe('variant identity (shared golden with the Python twin)', () => {
  it('has the same match defaults', () => {
    expect({ ...MATCH_DEFAULTS }).toEqual(GOLDEN.defaults);
  });

  it('builds the same keys', () => {
    for (const { args, key } of GOLDEN.keys) expect(variantKey(...args), JSON.stringify(args)).toBe(key);
  });

  it('buckets lengths the same way (exact below 50 bp)', () => {
    for (const [n, bucket] of GOLDEN.buckets) expect(lengthBucket(n), String(n)).toBe(bucket);
  });

  it('matches the same pairs, either way round', () => {
    for (const m of GOLDEN.matches) {
      expect(sameVariant(m.a, m.b, m.options), m.label).toBe(m.same);
      expect(sameVariant(m.b, m.a, m.options), `${m.label} (swapped)`).toBe(m.same);
    }
  });

  it('groups the same records into the same variants whatever the input order', () => {
    const want = GOLDEN.groups.expect;
    const got = (recs: VariantRecord[]) => groupVariants(recs).map(g => ({ variantKey: g.variantKey, matched: g.matched, ids: g.records.map(r => r.id) }));
    expect(got(GOLDEN.groups.records)).toEqual(want);
    expect(got([...GOLDEN.groups.records].reverse())).toEqual(want);
  });

  it('keeps an unmatched variant on its own, marked not matched, and joins across a bucket edge', () => {
    const groups = groupVariants(GOLDEN.groups.records);
    expect(groups.find(g => g.records.length === 1 && g.kind === 'ins')?.matched).toBe(false);
    const edge = groups.find(g => g.records.some(r => r.length === 63));
    expect(edge?.records.map(r => r.length)).toEqual([64, 63]);
  });
});

describe('evidence policy and chromosome names', () => {
  it('defaults equal today\'s per-source defaults', () => {
    expect(DEFAULT_EVIDENCE_POLICY).toEqual({ includePutative: true, includeConflicting: false, includeAmbiguous: false,
      includeDuplicates: false, includeQcFail: false });
    expect(normalizeEvidencePolicy({ includePutative: false, includeAmbiguous: 'yes' as unknown as boolean })).toEqual(
      { ...DEFAULT_EVIDENCE_POLICY, includePutative: false });
    expect(normalizeEvidencePolicy(null)).toEqual(DEFAULT_EVIDENCE_POLICY);
  });

  it('canonicalises aliases and leaves other contigs alone', () => {
    expect(['3', 'chr3', 'CHR3'].map(canonicalChrom)).toEqual(['chr3', 'chr3', 'chr3']);
    expect(['MT', 'chrM', 'm'].map(canonicalChrom)).toEqual(['chrM', 'chrM', 'chrM']);
    expect(canonicalChrom('scaffold_7')).toBe('scaffold_7');
  });

  it('tells count cells from status cells', () => {
    expect(cellHasCounts({ carriers: 3, n: 9, from: 'sv_cluster' })).toBe(true);
    expect(cellHasCounts({ status: 'not_scanned' })).toBe(false);
    expect(cellHasCounts(undefined)).toBe(false);
  });
});

describe('small insertions carry their inserted bases (Codex r1 HIGH 1, shared golden)', () => {
  it('groups +T, +G and insertions of unknown bases as the Python twin does, with unique keys, whatever the order', () => {
    for (const c of GOLDEN.groups_insertions) {
      const got = (recs: VariantRecord[]) => groupVariants(recs, c.options ?? undefined)
        .map(g => ({ variantKey: g.variantKey, matched: g.matched, ids: g.records.map(r => r.id) }));
      expect(got(c.records), c.label).toEqual(c.expect);
      expect(got([...c.records].reverse()), c.label).toEqual(c.expect);
      const keys = groupVariants(c.records, c.options ?? undefined).map(g => g.variantKey);
      expect(new Set(keys).size, c.label).toBe(keys.length);
    }
  });
});

describe('one canonical identity across sources (Codex audit 63 D-1, D-3, D-10; shared golden)', () => {
  const got = (recs: VariantRecord[]) => groupVariants(recs).map(g => ({ variantKey: g.variantKey, matched: g.matched,
    ids: g.records.map(r => String(r.id)).sort() }));

  it('pools one insertion from a SNP scan, a var layer, a lift difference and a graph feature; keeps A>C and A>G apart', () => {
    expect(got(GOLDEN.cross_source.records)).toEqual(GOLDEN.cross_source.expect);
    expect(got([...GOLDEN.cross_source.records].reverse())).toEqual(GOLDEN.cross_source.expect);
    const keys = GOLDEN.cross_source.expect.map(g => g.variantKey);
    expect(keys).toContain('chr3|ins|100|1|+T');
    expect(keys).toContain('chr3|snv|21000-21001|1|A/C');
    expect(keys).toContain('chr3|snv|21000-21001|1|A/G');
  });

  it('decodes SNP ids as the Python decoder does', () => {
    for (const { id, parsed } of GOLDEN.snp_ids) expect(parseSnpId(id), id).toEqual(parsed);
  });

  it('tells compatible SNP ids (another kind or length at a position never is)', () => {
    const p = (id: string) => parseSnpId(id)!;
    // directional (m1 #8): a 3.2.0 id is answered by the call that knows its bases; a known allele never by an unknown one
    expect(snpIdsCompatible(p('99:ins:ref/+1'), p('99:ins:ref/+1:T'))).toBe(true);
    expect(snpIdsCompatible(p('99:ins:ref/+1:T'), p('99:ins:ref/+1'))).toBe(false);
    expect(snpIdsCompatible(p('99:ins:ref/+1:T'), p('99:ins:ref/+1:G'))).toBe(false);
    expect(snpIdsCompatible(p('99:ins:ref/+1:T'), p('99:snv:A/G'))).toBe(false);
    expect(snpIdsCompatible(p('99:snv:G/A'), p('99:snv:A/G'))).toBe(true);
    expect(snpIdsCompatible(p('99:snv:A/T'), p('99:snv:A/G'))).toBe(false);
  });
});
