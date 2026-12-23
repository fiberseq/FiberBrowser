/**
 * Variants › Inspect's model (3.2.1, V4): what the focused variant is, which pooled Find row it is (its "seen as"
 * aliases), the carrier requests for each alias (`POST /api/variants/carriers`, the shared policy) and how a graph
 * insertion's paths read (carried / absent / other allele / unresolved). Pure functions, tested in inspect.test.ts.
 */
import { parseSnpId, sameVariant, normalizeKind, type CarrierCounts, type CarriersResponse, type FindRow, type VariantKind, type VariantRecord } from '../variantIdentity';
import { svClusterOfFeature, svMatches, svOfFeature } from '../svFeatures';
import type { VariantRef } from '../variantsState';
import { resolveRefRow } from '../variantRefIdentity';
import type { GraphFeatureInfo, CarrierRead as GraphCarrierRead } from '../../graphPanel/carriers/api';

/** Tunables (parameters with defaults; the report records them). */
export const INSPECT_DEFAULTS = Object.freeze({
  /** bp either side of the focus that Find is asked about to name its aliases. */
  findPad: 500,
  /** The most carrier requests the card makes (one per alias). */
  maxCarrierRequests: 6,
  /** Native zygosity from the carrier share (carriers / (carriers + non-carriers)): heterozygous inside, homozygous above. */
  hetShare: [0.2, 0.8] as const,
  /** The least informative reads a native zygosity call needs. */
  zygosityMinReads: 8,
  /** bp either side of a native SV the carrier façade reads when no panel view covers it. */
  nativeWindow: 2000,
  /** A fuzzy Find-row match (no exact alias or key) is taken only when the next candidate is this many bp worse
   * (|Δposition| + |Δlength|); closer than that, the match is ambiguous and the card says so (Codex r1 HIGH 4). */
  fuzzyMarginBp: 10,
});

const KIND_WORD: Record<string, string> = { ins: 'Insertion', del: 'Deletion', snv: 'SNP', mnv: 'MNV', rep: 'Replacement', inv: 'Inversion', cpx: 'Complex', unr: 'Variant' };
const KIND_TAG: Record<string, string> = { ins: 'INS', del: 'DEL', snv: 'SNP', mnv: 'MNV', rep: 'REP', inv: 'INV', cpx: 'CPX', unr: 'VAR' };

export interface FocusInfo {
  kind: VariantKind;
  tag: string;
  word: string;
  chrom: string;
  start: number;
  end: number;
  /** Allele length when known (an SV's, or a key's exact length); else null. */
  length: number | null;
  /** Length read from a bucketed key (approximate: for matching only). */
  approxLength: number | null;
  source: 'sv' | 'diff' | 'graph' | 'snp';
}

/** The variantKey's parts: chrom|kind|where|length bucket. */
export function parseVariantKey(key: string | undefined): { kind: VariantKind; length: number | null; approx: number | null } | null {
  if (!key) return null;
  const [, kind, , bucket] = key.split('|');
  if (!kind || bucket === undefined) return null;
  if (/^\d+$/.test(bucket)) return { kind: normalizeKind(kind), length: Number(bucket), approx: Number(bucket) };
  const m = /^(\d+)-(\d+)$/.exec(bucket);
  return { kind: normalizeKind(kind), length: null, approx: m ? Math.round((Number(m[1]) + Number(m[2])) / 2) : null };
}

const sourceOf = (k: string): FocusInfo['source'] => (k === 'var-diff' ? 'diff' : k === 'graph-bubble' ? 'graph' : k === 'var-snp' ? 'snp' : 'sv');

export function describeFocus(focus: VariantRef): FocusInfo {
  const kindName = focus.kind as string;
  const sv = svOfFeature(focus);
  const parsed = parseVariantKey(focus.variantKey);
  let start = Math.trunc(focus.start ?? sv?.ref ?? 0);
  // No key: a SNP is a SNP; a zero-width span (a hub bubble's or difference's boundary) is an insertion.
  // A SNP ref without a key: the call its id names (an insertion, a deletion or a substitution; Codex audit 63 D-17),
  // on variant_identity.from_snp's span.
  const snpId = !parsed && kindName === 'var-snp' ? parseSnpId(/^snp:[^:]*:[^:]*:(.+)$/.exec(focus.id)?.[1] ?? focus.id) : null;
  let kind: VariantKind = parsed?.kind ?? (snpId ? snpId.kind : kindName === 'var-snp' ? 'snv' : focus.start != null && focus.start === focus.end ? 'ins' : 'unr');
  let length = parsed?.length ?? snpId?.length ?? null;
  let approx = parsed?.approx ?? null;
  let end = Math.trunc(focus.end ?? start);
  if (snpId) {
    start = snpId.kind === 'ins' ? snpId.pos + 1 : snpId.pos;
    end = snpId.kind === 'del' ? snpId.pos + snpId.length : snpId.kind === 'ins' ? start : snpId.pos + 1;
  }
  if (sv) {
    kind = sv.t === 'I' ? 'ins' : 'del';
    length = approx = sv.len;
    end = sv.t === 'I' ? sv.ref : sv.ref + sv.len;
  }
  if (kind === 'ins') end = start;
  return { kind, tag: KIND_TAG[kind] ?? 'VAR', word: KIND_WORD[kind] ?? 'Variant', chrom: focus.chrom ?? '', start, end, length,
    approxLength: approx, source: sourceOf(kindName) };
}

/** "+296 bp", "−1.2 kb", "1 bp". */
export function sizeText(kind: VariantKind, length: number | null | undefined): string | null {
  if (length == null || !Number.isFinite(length)) return null;
  const n = Math.abs(length);
  const t = n >= 10_000 ? `${Math.round(n / 1000)} kb` : n >= 1000 ? `${(n / 1000).toFixed(1)} kb` : `${n} bp`;
  return kind === 'ins' ? `+${t}` : kind === 'del' ? `−${t}` : t;
}

export function locusText(chrom: string, start: number): string {
  return `${chrom}:${(start + 1).toLocaleString('en-US')}`;
}

/** The record a focus is, for matching against Find's rows. */
export function focusRecord(focus: VariantRef): VariantRecord {
  const f = describeFocus(focus);
  return { source: f.source, chrom: f.chrom, kind: f.kind, start: f.start, end: f.end, length: f.approxLength, id: focus.id,
    dataset: focus.datasetId ?? null };
}

export interface FindRowMatch {
  row: FindRow | null;
  /** Several rows match the focus about as well (no exact alias or key): none is taken. */
  ambiguous: FindRow[];
}

/**
 * The Find row that is this focus (Codex r1 HIGH 4: never a neighbour before the exact one):
 * 1. exact: an alias of the focus's own source naming it (an SV of its dataset by id or by its t, ref and len; a lift
 *    difference or SNP by id), else the row with the focus's variantKey;
 * 2. fuzzy: SV aliases within the SV row's jitter rule (svMatches) and rows the identity rule joins to the focus, ranked
 *    by |Δposition| + |Δlength|. The best is taken when it is unambiguous (the next is more than `fuzzyMarginBp` worse);
 *    otherwise no row, and the candidates are returned as ambiguous.
 */
export function resolveFindRow(rows: readonly FindRow[], focus: VariantRef, opts: { fuzzyMarginBp: number } = INSPECT_DEFAULTS): FindRowMatch {
  const f = describeFocus(focus);
  const sv = svOfFeature(focus);
  const dsOf = (a: FindRow['aliases'][number]) => (a.dataset ?? a.datasetId ?? null) as string | null;
  // exact: the focus's own records, then its key, then an older key that fits one row only (variantRefIdentity.ts,
  // Codex r3 HIGH 1: never another dataset's variant because the pool changed)
  const exact = resolveRefRow(focus, rows as FindRow[]);
  if (exact) return { row: exact, ambiguous: [] };
  const score = new Map<FindRow, number>();
  const offer = (r: FindRow, s: number) => { if (!score.has(r) || s < score.get(r)!) score.set(r, s); };
  if (sv) {
    for (const r of rows) {
      for (const a of r.aliases) {
        if (a.source !== 'sv' || dsOf(a) !== (focus.datasetId ?? null) || (a.t !== 'I' && a.t !== 'D')) continue;
        const other = { t: a.t as 'I' | 'D', ref: Number(a.ref), len: Number(a.len) };
        if (svMatches(sv, other)) offer(r, Math.abs(other.ref - sv.ref) + Math.abs(other.len - sv.len));
      }
    }
  }
  const rec = focusRecord(focus);
  for (const r of rows) {
    if (sameVariant({ ...rec, source: rec.source === 'graph' ? 'snp' : rec.source, dataset: '\u0000focus' },
      { source: 'graph', chrom: r.chrom, kind: r.kind, start: r.start, end: r.end, length: r.length, dataset: null },
      { match_length: rec.length != null })) {
      offer(r, Math.abs(r.start - f.start) + (rec.length != null ? Math.abs(r.length - rec.length) : 0));
    }
  }
  const ranked = [...score.entries()].sort((a, b) => a[1] - b[1] || a[0].start - b[0].start);
  if (!ranked.length) return { row: null, ambiguous: [] };
  if (ranked.length === 1 || ranked[1][1] - ranked[0][1] > opts.fuzzyMarginBp) return { row: ranked[0][0], ambiguous: [] };
  const close = ranked.filter(([, s]) => s - ranked[0][1] <= opts.fuzzyMarginBp).map(([r]) => r).sort((a, b) => a.start - b.start);
  return { row: null, ambiguous: close };
}

/** The Find row that is this focus, or null (none, or an ambiguous match: `resolveFindRow` says which). */
export function matchFindRow(rows: readonly FindRow[], focus: VariantRef): FindRow | null {
  return resolveFindRow(rows, focus).row;
}

/**
 * Whether the lens consensus is this variant's bases (Codex r1 HIGH 9): an insertion of the same dataset, on the same
 * reference and chromosome, and the same SV cluster (exact ref and len) as the focus, or as an SV alias of its resolved
 * Find row of that dataset. A consensus without its cluster is no variant's.
 */
export function consensusIsFocus(consensus: { datasetId: string; chrom: string; genome: string | null; ref: number | null; len: number | null } | null,
  focus: VariantRef, row: FindRow | null, genomeOf: (datasetId: string) => string | null, same: (a: string, b: string) => boolean): boolean {
  if (!consensus || consensus.ref == null || consensus.len == null) return false;
  if ((genomeOf(consensus.datasetId) ?? null) !== (consensus.genome ?? null)) return false;
  if (!focus.chrom || !same(consensus.chrom, focus.chrom)) return false;
  const sv = svOfFeature(focus);
  const candidates: Array<{ datasetId: string | null; t: string; ref: number; len: number }> = sv
    ? [{ datasetId: focus.datasetId ?? null, ...sv }]
    : (row?.aliases ?? []).filter(a => a.source === 'sv').map(a => ({ datasetId: (a.dataset ?? a.datasetId ?? null) as string | null, t: String(a.t), ref: Number(a.ref), len: Number(a.len) }));
  return candidates.some(c => c.t === 'I' && c.datasetId === consensus.datasetId && c.ref === consensus.ref && c.len === consensus.len);
}

/**
 * Whether the lens holds this focus's insertion (Codex audit 63 D-16): a lens kept from an earlier focus is never shown
 * as this one's reads or sequence. A click-position seek is a new request (it becomes the focus when it resolves); no
 * focus: the lens is its own.
 */
export function lensIsFocus(lens: { datasetId: string; chrom: string; ref?: number | null; len?: number | null; seek?: boolean } | null,
  focus: VariantRef | undefined, row: FindRow | null, same: (a: string, b: string) => boolean): boolean {
  if (!lens) return false;
  if (!focus || lens.seek) return true;
  return consensusIsFocus({ datasetId: lens.datasetId, chrom: lens.chrom, genome: null, ref: lens.ref ?? null, len: lens.len ?? null },
    focus, row, () => null, same);
}

export type CarrierRequest = { label: string; datasetId: string | null; source: 'native' | 'lifted' | 'graph'; body: Record<string, unknown> };

/** One carrier request per alias of the row (or of the focus alone), at most `max`. */
export function carrierRequests(row: FindRow | null, focus: VariantRef, opts: { window: (datasetId: string, ref: number, end: number) => [number, number];
  graphAllowed: boolean; liftedAllowed: boolean; max?: number }): CarrierRequest[] {
  const out: CarrierRequest[] = [];
  const seen = new Set<string>();
  const push = (r: CarrierRequest) => {
    const k = `${r.source}|${r.datasetId ?? JSON.stringify(r.body.feature ?? '')}`;
    if (seen.has(k)) {
      // A richer alias (one knowing its replaced span) replaces an earlier geometry-free request (Codex audit 63 D-13).
      const i = out.findIndex(x => `${x.source}|${x.datasetId ?? JSON.stringify(x.body.feature ?? '')}` === k);
      if (i >= 0 && r.body.ref_end != null && out[i].body.ref_end == null) out[i] = r;
      return;
    }
    if (out.length >= (opts.max ?? INSPECT_DEFAULTS.maxCarrierRequests)) return;
    seen.add(k); out.push(r);
  };
  const chrom = row?.chrom ?? focus.chrom ?? '';
  // A replaced span (a replacement's own end, whether classified as a deletion or an insertion: Codex audit 63 D-13)
  // is asked for as such (ref_end), not as ref + len (a deletion) or the boundary alone (an insertion).
  const native = (datasetId: string, t: string, ref: number, len: number, refEnd?: number | null) => {
    const end = refEnd ?? (t === 'I' ? ref : ref + len);
    const [start, stop] = opts.window(datasetId, ref, end);
    push({ label: datasetId, datasetId, source: 'native', body: { source: 'native', dataset_id: datasetId, chrom: focus.chrom ?? chrom, start, end: stop, t, ref, len,
      ...(refEnd != null ? { ref_end: refEnd } : {}) } });
  };
  const sv = svClusterOfFeature(focus);
  if (sv && focus.datasetId) native(focus.datasetId, sv.t, sv.ref, sv.len, sv.ref_len != null ? sv.end : null);
  for (const a of row?.aliases ?? []) {
    const ds = (a.dataset ?? a.datasetId ?? null) as string | null;
    if (a.source === 'sv' && ds && (a.t === 'I' || a.t === 'D')) {
      native(ds, a.t as string, Number(a.ref), Number(a.len), typeof a.ref_len === 'number' && typeof a.end === 'number' ? a.end : null);
    } else if (a.source === 'diff' && ds && opts.liftedAllowed) {
      // The row's position is its representative's (an SV's may sit a few bp off): useInspectData places it on the
      // difference's own boundary (by its id) before asking, as the façade's golden does (pos, end, item_id).
      push({ label: ds, datasetId: ds, source: 'lifted', body: { source: 'lifted', dataset_id: ds, chrom, pos: row!.start, end: Math.max(row!.start, row!.end),
        ...(a.id ? { item_id: a.id } : {}) } });
    } else if (a.source === 'graph' && opts.graphAllowed && a.registration_id && a.id) {
      push({ label: 'graph', datasetId: null, source: 'graph', body: { source: 'graph', registration_id: a.registration_id, revisions: a.revisions, feature: a.id } });
    }
  }
  return out;
}

/** "41 confirmed · 3 putative · 33 reference" (native), "41 carriers · 37 non-carriers" (lifted, graph). */
export function carrierLine(source: CarriersResponse['source'], counts: CarrierCounts, tiers: Record<string, number>): string {
  const parts: string[] = [];
  if (source === 'native') {
    const confirmed = tiers.confirmed ?? 0, putative = tiers.putative ?? 0;
    const other = Math.max(0, counts.carrier - confirmed - putative);
    parts.push(`${confirmed.toLocaleString()} confirmed`);
    if (putative) parts.push(`${putative.toLocaleString()} putative`);
    if (other) parts.push(`${other.toLocaleString()} other carriers`);
    parts.push(`${counts.non_carrier.toLocaleString()} reference`);
  } else {
    parts.push(`${counts.carrier.toLocaleString()} carriers`, `${counts.non_carrier.toLocaleString()} non-carriers`);
  }
  if (counts.conflicting) parts.push(`${counts.conflicting} conflicting`);
  if (counts.ambiguous) parts.push(`${counts.ambiguous} ambiguous`);
  if (counts.other_allele) parts.push(`${counts.other_allele} other allele`);
  if (counts.not_covering) parts.push(`${counts.not_covering.toLocaleString()} not covering`);
  return parts.join(' · ');
}

/** Carriers per haplotype of a lifted or graph answer ("hap1 41"), from its reads. */
export function carriersByHap(reads: CarriersResponse['reads']): Array<[string, number]> {
  const by = new Map<string, number>();
  for (const r of reads ?? []) if (r.status === 'carrier' && r.hap) by.set(r.hap, (by.get(r.hap) ?? 0) + 1);
  return [...by.entries()].sort((a, b) => a[0].localeCompare(b[0]));
}

/** Zygosity: the graph's own word, else from native evidence (the carrier share), else null. */
export function zygosityOf(responses: readonly CarriersResponse[], opts = INSPECT_DEFAULTS): { word: string; from: 'graph' | 'native' } | null {
  const graph = responses.find(r => r.source === 'graph' && r.variant.zygosity && r.variant.zygosity !== 'none');
  if (graph?.variant.zygosity) return { word: graph.variant.zygosity, from: 'graph' };
  const native = responses.find(r => r.source === 'native');
  if (!native) return null;
  const n = native.counts.carrier + native.counts.non_carrier;
  if (n < opts.zygosityMinReads || !native.counts.carrier) return null;
  const share = native.counts.carrier / n;
  return { word: share > opts.hetShare[1] ? 'homozygous' : share >= opts.hetShare[0] ? 'heterozygous' : 'low carrier share', from: 'native' };
}

export type PathStatus = 'carried' | 'absent' | 'other allele' | 'unresolved';

export interface PathRow { path: string; status: PathStatus; bp: number; reads: number; reason?: string; interior?: number[] }

/** A graph insertion's paths: carried / absent / other allele / unresolved, with the reads drawn on each. */
export function pathRows(feature: GraphFeatureInfo, reads: readonly Pick<GraphCarrierRead, 'path' | 'status'>[]): PathRow[] {
  const keys = [...new Set([...feature.carrier_paths, ...feature.non_carrier_paths, ...Object.keys(feature.paths ?? {})])];
  return keys.map(path => {
    const p = feature.paths?.[path];
    const status: PathStatus = feature.carrier_paths.includes(path) ? 'carried' : feature.non_carrier_paths.includes(path) ? 'absent'
      : /other|differ|length/i.test(`${p?.status ?? ''} ${p?.reason ?? ''}`) ? 'other allele' : 'unresolved';
    const bp = p?.bp ?? (status === 'carried' ? feature.bp : 0);
    const n = reads.filter(r => r.path === path && r.status !== 'not covering').length;
    return { path, status, bp, reads: n, ...(p?.reason ? { reason: p.reason } : {}), ...(p?.interior ? { interior: p.interior } : {}) };
  }).sort((a, b) => (a.status === 'carried' ? 0 : 1) - (b.status === 'carried' ? 0 : 1) || a.path.localeCompare(b.path));
}

/** "Same feature as live-lift difference d-1 of A · lifted and SV +296 of A · aligned (matched by boundary and allele length)." */
export function sameAsText(row: FindRow | null, label: (datasetId: string) => string, except: 'sv' | 'diff' | 'graph' | 'snp'): string | null {
  if (!row || !row.matched) return null;
  const parts: string[] = [];
  const rank: Record<string, number> = { diff: 0, sv: 1, graph: 2, snp: 3 };
  for (const a of [...row.aliases].sort((x, y) => (rank[x.source] ?? 9) - (rank[y.source] ?? 9))) {
    if (a.source === except) continue;
    const ds = (a.dataset ?? a.datasetId) as string | undefined;
    if (a.source === 'diff') parts.push(`live-lift difference ${a.id ?? ''} of ${ds ? label(ds) : 'a lifted dataset'}`.replace('  ', ' '));
    else if (a.source === 'sv') parts.push(`SV ${sizeText(row.kind, Number(a.len)) ?? ''} of ${ds ? label(ds) : 'a dataset'}`);
    else if (a.source === 'graph') parts.push(`graph insertion ${String(a.id ?? '').split(':').slice(0, 3).join(':')}`);
    else if (a.source === 'snp') parts.push(`SNP ${a.id ?? ''}`);
  }
  if (!parts.length) return null;
  return `Same feature as ${[...new Set(parts)].join(' and ')} (matched by boundary and allele length).`;
}
