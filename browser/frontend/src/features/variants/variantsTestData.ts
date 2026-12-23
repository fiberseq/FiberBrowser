/** Test data for the Variants panel's tests. */
import type { Snp, SnpScan } from './api';
import type { FindResponse, FindRow } from './variantIdentity';

export function snp(pos: number, extra: Partial<Snp> = {}): Snp {
  return {
    id: `${pos}:snv:A/G`, pos, kind: 'snv', ref: 'A', alleles: ['A', 'G'], alt: 'G', length: 0, depth: 30, counts: { A: 20, G: 10 },
    minor: 10, maf: 0.33, strands: { fwd: { depth: 15, minor: 5, major: 10 }, rev: { depth: 15, minor: 5, major: 10 } },
    strand_balance: 0.5, both_strands: true, daf_safe: null, daf_reason: '', low_depth: false, passes: true, ...extra,
  };
}

export function scan(snps: Snp[], extra: Partial<SnpScan> = {}): SnpScan {
  return {
    scan_key: 'k1', dataset_id: 'ds1', region: { chrom: 'chrSNP', start: 7000, end: 11000 },
    params: { min_maf: 0.1, min_depth: 20, both_strands: true, min_bq: 20, min_mapq: 20, mode: 'auto', max_indel: 30, include_duplicates: false },
    mode: 'basecall', chemistry: null, reference: 'fasta', n_reads: 35, median_depth: 32, fixed: 0, snps,
    directions: { CT: 0, GA: 0, none: 35 }, hp: { tagged: 0, values: {}, untagged: 35 }, daf_policy: 'p', elapsed_ms: 5, cached: false,
    ...extra,
  };
}

// ── POST /api/variants/find responses (Find's pooled table) ──────────────────

type FindDs = { id: string; label?: string; kind?: 'native' | 'lifted' };

/** A SNP row of a find response: a scan call in each dataset of `cells` (others not scanned / lifted: not scanned). */
export function findSnpRow(s: Snp, datasets: FindDs[], cells: Record<string, { carriers: number; n: number } | string>, scanKey = 'k1'): FindRow {
  return {
    variantKey: `chrSNP|snv|${s.pos}|1`, kind: 'snv', chrom: 'chrSNP', start: s.pos, end: s.pos + 1, length: 1,
    matched: Object.values(cells).filter(c => typeof c !== 'string').length > 1, seen_as: ['snp'],
    aliases: datasets.filter(d => typeof cells[d.id] === 'object').map(d => ({ source: 'snp' as const, id: s.id, dataset: d.id, datasetId: d.id, scan_key: scanKey })),
    findKinds: ['snps'],
    cells: Object.fromEntries(datasets.map(d => {
      const c = cells[d.id];
      return [d.id, { snp: typeof c === 'object' ? { carriers: c.carriers, n: c.n, maf: c.carriers / c.n, from: 'snp_scan', alleles: s.alleles, alt: s.alt, ref: s.ref,
        variant_kind: s.kind, length: s.length, passes: s.passes } : { status: (c ?? (d.kind === 'lifted' ? 'lifted_not_scanned' : 'not_scanned')) as never } }];
    })),
  };
}

/** An SV row (an insertion or deletion of the SV row) with a cell per dataset. */
export function findSvRow(sv: { t: 'I' | 'D'; ref: number; len: number }, datasets: FindDs[], cells: Record<string, { carriers: number; n: number } | string>,
  extra: Partial<FindRow> = {}): FindRow {
  const ins = sv.t === 'I';
  return {
    variantKey: `chrSNP|${ins ? 'ins' : 'del'}|${ins ? sv.ref : `${sv.ref}-${sv.ref + sv.len}`}|${sv.len}`, kind: ins ? 'ins' : 'del', chrom: 'chrSNP',
    start: sv.ref, end: ins ? sv.ref : sv.ref + sv.len, length: sv.len, matched: true, seen_as: ['sv'],
    aliases: datasets.filter(d => typeof cells[d.id] === 'object' && d.kind !== 'lifted')
      .map(d => ({ source: 'sv' as const, id: `${sv.t}:${sv.ref}:${sv.len}`, dataset: d.id, datasetId: d.id, t: sv.t, ref: sv.ref, len: sv.len, end: ins ? sv.ref : sv.ref + sv.len })),
    findKinds: ins ? ['svs', 'insertions'] : ['svs'],
    cells: Object.fromEntries(datasets.map(d => {
      const c = cells[d.id];
      const key = d.kind === 'lifted' ? 'diff' : 'sv';
      return [d.id, { [key]: typeof c === 'object'
        ? { carriers: c.carriers, n: c.n, informative: c.n, tiers: { confirmed: c.carriers, putative: 0, conflicting: 0, ambiguous: 0 }, from: 'sv_cluster' }
        : { status: (c ?? 'not_applicable') as never } }];
    })),
    ...extra,
  };
}

export function findResponse(datasets: FindDs[], rows: FindRow[], extra: Partial<FindResponse> = {}): FindResponse {
  const kinds = ['snps', 'indels', 'svs', 'insertions', 'differences', 'bubbles'] as const;
  return {
    region: { chrom: 'chrSNP', start: 7000, end: 11000 },
    policy: { includePutative: true, includeConflicting: false, includeAmbiguous: false, includeDuplicates: false, includeQcFail: false },
    match: { d_match: 20, min_allele_fraction: 0.5, min_reciprocal: 0.5, match_length: true, sv_floor_bp: 50, unknown_insertion: 'separate' },
    kinds: [...kinds], kind_counts: Object.fromEntries(kinds.map(k => [k, rows.filter(r => r.findKinds.includes(k)).length])) as FindResponse['kind_counts'],
    datasets: datasets.map(d => ({ dataset_id: d.id, label: d.label ?? d.id, kind: d.kind ?? 'native',
      sources: d.kind === 'lifted' ? { sv: { status: 'lifted_not_scanned' }, snp: { status: 'lifted_not_scanned' }, diff: { status: 'computed' } }
        : { sv: { status: 'computed' }, snp: { status: 'cached' }, diff: { status: 'not_lifted' } } })),
    graph: { status: 'no_graph', message: 'no graph package is registered' }, rows, max_counts: 40, counted: 0, ...extra,
  };
}
