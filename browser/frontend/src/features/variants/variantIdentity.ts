/**
 * Variant identity (FiberBrowser 3.2.1 Variants, CONTRACT §2): the TS twin of `browser/services/variant_identity.py`.
 * Both are held to one golden, `tests/fixtures/variants/variant_identity_golden.json` (variantIdentity.test.ts and
 * tests/test_variant_identity.py); the module doc of the Python file is the specification.
 *
 * - `variantKey` = `chrom|kind|boundary-or-span|length bucket` on the target genome (canonical chromosome; kind
 *   snv/mnv/ins/del/rep/inv/cpx/unr; an insertion's boundary, else `start-end`; the allele length exactly below 50 bp,
 *   else its 2^(k/8) bucket `lo-hi`); a SNV with known alleles adds them, unordered: `chr3|snv|7000-7001|1|A/G`; a small
 *   insertion with known inserted bases adds them: `chr3|ins|7000|1|+T` (Y / R: a DAF scan's C-or-T / A-or-G); a small
 *   insertion of unknown bases kept apart (`unknown_insertion: 'separate'`) adds its own scope, `|@<dataset>` (with
 *   `:<haplotype>` for a lift difference of one haplotype), whatever else is pooled (Codex r3); under `match` a group
 *   joining unknown and known bases takes the known ones; groups that would still share a key add `|@<dataset>` of
 *   their representative. A saved ref is resolved by its exact aliases first, then by key (inspectModel.ts).
 * - Matching: below `sv_floor_bp` (both records; default 50, Find passes its SV min length) exact identity: one position,
 *   one allele length and, when both know them, one allele pair; an insertion its inserted bases (`inserted`), and where
 *   either's are unknown `unknown_insertion` decides (`separate`, default; `match`: 3.2.1 V0's rule). SV-scale: insertions within `D_MATCH` bp whose shorter allele is at least `min_allele_fraction` of the longer one
 *   (the SV cluster ↔ graph feature bridge, also SV ↔ lift difference and graph ↔ lift difference); other kinds by
 *   reciprocal 50% overlap. One source in one dataset (and haplotype) never matches itself, and a group never holds two
 *   different allele pairs or inserted sequences. A matched group takes its
 *   representative's key (source rank sv < diff < graph < snp, then position); an unmatched record is "not matched".
 *
 * Also the shared `EvidencePolicy` (CONTRACT §1) with today's per-source defaults, and the response types of
 * `POST /api/variants/carriers` and `POST /api/variants/find`.
 */
import { D_MATCH, MIN_RECIPROCAL } from '../hub/matching';

export { D_MATCH, MIN_RECIPROCAL };
export const MIN_ALLELE_FRACTION = 0.5;   // services/graph_panel/carriers.py DEFAULTS.min_allele_fraction
export const EXACT_BELOW_BP = 50;
export const BUCKETS_PER_DOUBLING = 8;
/** services/sv_events.py SV_MIN_LEN_DEFAULT: below it (both records) a variant is matched exactly. */
export const SV_FLOOR_BP = 50;

// ── Evidence policy ──────────────────────────────────────────────────────────

export interface EvidencePolicy {
  includePutative: boolean;     // default true (the SVs tab's box, /api/sv/split's default)
  includeConflicting: boolean;  // default false
  includeAmbiguous: boolean;    // default false
  includeDuplicates: boolean;   // default false (the read track's Show duplicates)
  includeQcFail: boolean;       // default false (Show QC-fail reads)
}

export const DEFAULT_EVIDENCE_POLICY: Readonly<EvidencePolicy> = Object.freeze({
  includePutative: true, includeConflicting: false, includeAmbiguous: false, includeDuplicates: false, includeQcFail: false,
});

/** A policy from saved or partial values: missing or non-boolean fields take their defaults. */
export function normalizeEvidencePolicy(raw?: Partial<Record<keyof EvidencePolicy, unknown>> | null): EvidencePolicy {
  const out = { ...DEFAULT_EVIDENCE_POLICY };
  for (const k of Object.keys(out) as Array<keyof EvidencePolicy>) {
    const v = raw?.[k];
    if (typeof v === 'boolean') out[k] = v;
  }
  return out;
}

// ── Keys ─────────────────────────────────────────────────────────────────────

export type VariantKind = 'snv' | 'mnv' | 'ins' | 'del' | 'rep' | 'inv' | 'cpx' | 'unr';
export type VariantSource = 'sv' | 'diff' | 'graph' | 'snp';

const KIND_ALIASES: Record<string, VariantKind> = {
  snv: 'snv', snp: 'snv', mnv: 'mnv',
  i: 'ins', ins: 'ins', insertion: 'ins',
  d: 'del', del: 'del', deletion: 'del',
  rep: 'rep', replacement: 'rep', substitution: 'rep',
  inv: 'inv', inversion: 'inv',
  cpx: 'cpx', complex: 'cpx', aligned_bubble: 'cpx',
  unr: 'unr', unresolved: 'unr', no_correspondence: 'unr',
};

export function normalizeKind(kind: unknown): VariantKind {
  return KIND_ALIASES[String(kind ?? '').trim().toLowerCase()] ?? 'unr';
}

export function canonicalChrom(name: unknown): string {
  const s = String(name ?? '');
  const core = s.toLowerCase().startsWith('chr') ? s.slice(3) : s;
  const up = core.toUpperCase();
  if (up === 'M' || up === 'MT') return 'chrM';
  if (/^\d+$/.test(core) || up === 'X' || up === 'Y') return `chr${up}`;
  return s;
}

export function lengthBucket(length: unknown): string {
  const n = Math.max(0, Math.trunc(Number(length) || 0));
  if (n < EXACT_BELOW_BP) return String(n);
  const k = Math.floor(Math.log2(n) * BUCKETS_PER_DOUBLING);
  const lo = Math.ceil(2 ** (k / BUCKETS_PER_DOUBLING));
  const hi = Math.ceil(2 ** ((k + 1) / BUCKETS_PER_DOUBLING)) - 1;
  return `${Math.max(lo, EXACT_BELOW_BP)}-${Math.max(hi, lo)}`;
}

/** A SNV's two alleles as its identity: upper-case bases, sorted (major/minor order differs between datasets); null
 * when they are not two plain bases (an indel's `ref`/`+N` labels say no more than its length). */
export function normalizeAlleles(alleles: unknown): string[] | null {
  if (!Array.isArray(alleles) || alleles.length !== 2) return null;
  const bases = alleles.map(a => String(a ?? '').trim().toUpperCase());
  if (!bases.every(b => /^[ACGTN]+$/.test(b)) || bases[0] === bases[1]) return null;
  return [...bases].sort();
}

const DAF_CLASS: Record<string, string> = { C: 'Y', T: 'Y', A: 'R', G: 'R' };

/** A small insertion's inserted bases as its identity: upper-case A C G T (Y / R: a DAF read's C-or-T / A-or-G class)
 *  of the insertion's own length; null when unknown. */
export function normalizeInserted(seq: unknown, length?: number | null): string | null {
  if (typeof seq !== 'string') return null;
  const s = seq.trim().toUpperCase();
  if (!s || !/^[ACGTYR]+$/.test(s) || (length != null && s.length !== Math.trunc(length))) return null;
  return s;
}

export const dafClass = (seq: string): string => seq.replace(/[ACGT]/g, b => DAF_CLASS[b]);

/** Two known inserted sequences are one allele: equal, or equal by DAF class when either is a class (Y / R). */
export function sameInserted(x: string, y: string): boolean {
  return /[YR]/.test(x) || /[YR]/.test(y) ? dafClass(x) === dafClass(y) : x === y;
}

// ── SNP ids: one decoder (services/variant_identity.py parse_snp_id is the twin; shared golden `snp_ids`) ──────────

/** A SNP id decoded: `pos` the id's zero-based position (an insertion's anchor: its boundary is `pos + 1`), `alleles`
 *  as written (major/minor), `alt` an indel's event allele whichever side it is on (null for a SNV: the id does not say
 *  which base is the reference's), `length`, `inserted` an insertion's known bases. */
export interface ParsedSnpId { id: string; pos: number; kind: 'snv' | 'ins' | 'del'; alleles: [string, string]; alt: string | null;
  length: number; inserted: string | null; boundary: number }

const SNV_LABEL = /^(?:[ACGTN]+|REF|ALT\d*)$/;
/** The decoder's bounds, as services/variant_identity.py's: a position under 2^32, an indel of at most 100 kb. */
export const MAX_SNP_POS = 2 ** 32;
export const MAX_SNP_INDEL = 100_000;
const INDEL_LABEL = /^[+-][1-9]\d*$/;

/** The one SNP id decoder (`<pos>:<kind>:<a1>/<a2>[:<bases>]`), or null when the id is not one (Codex audit 63 D-10). */
export function parseSnpId(sid: unknown): ParsedSnpId | null {
  const text = String(sid ?? '');
  const parts = text.split(':');
  if ((parts.length !== 3 && parts.length !== 4) || !/^[0-9]{1,12}$/.test(parts[0])) return null;
  const pos = Number(parts[0]);
  if (pos >= MAX_SNP_POS) return null;
  const kind = parts[1];
  if (kind !== 'snv' && kind !== 'ins' && kind !== 'del') return null;
  const pair = parts[2].split('/');
  if (pair.length !== 2 || !pair[0] || !pair[1]) return null;
  const [a1, a2] = pair;
  let alt: string | null = null;
  let length = 1;
  if (kind === 'snv') {
    if (!SNV_LABEL.test(a1) || !SNV_LABEL.test(a2) || a1 === a2) return null;
    if (/^[ACGTN]+$/.test(a1 + a2)) {
      if (a1.length !== a2.length) return null;       // (a substitution's alleles are as long as each other)
      length = a1.length;
    }
  } else {
    const labels = [a1, a2].filter(a => a !== 'ref');
    const sign = kind === 'ins' ? '+' : '-';
    if (labels.length !== 1 || !INDEL_LABEL.test(labels[0]) || labels[0][0] !== sign) return null;
    alt = labels[0];
    length = Number(labels[0].slice(1));
    if (length > MAX_SNP_INDEL) return null;
  }
  let inserted: string | null = null;
  if (parts.length === 4) {
    inserted = parts[3].trim().toUpperCase();
    if (kind !== 'ins' || !inserted || !/^[ACGTYR]+$/.test(inserted) || inserted.length !== length) return null;
  }
  return { id: text, pos, kind, alleles: [a1, a2], alt, length, inserted, boundary: kind === 'ins' ? pos + 1 : pos };
}

/** Whether a requested SNP id `a` can be answered by a call `b`: the same position, kind and length, and alleles that
 *  do not contradict; an insertion request with known bases needs a call of the same bases (a call whose bases are
 *  unknown never stands for a known allele). services/variant_identity.py snp_ids_compatible (Codex audit 63 D-5 /
 *  D-17, m1 #8). */
export function snpIdsCompatible(a: ParsedSnpId, b: ParsedSnpId): boolean {
  if (a.pos !== b.pos || a.kind !== b.kind || a.length !== b.length) return false;
  if (a.kind === 'snv') {
    const pa = normalizeAlleles(a.alleles), pb = normalizeAlleles(b.alleles);
    return !pa || !pb || pa.join('/') === pb.join('/');
  }
  if (a.kind === 'ins' && a.inserted) return Boolean(b.inserted) && sameInserted(a.inserted, b.inserted!);
  return true;
}

export function variantKey(chrom: string, kind: unknown, start: number, end?: number | null, length?: number | null,
  alleles?: readonly string[] | null, inserted?: string | null): string {
  const k = normalizeKind(kind);
  const s = Math.trunc(start);
  const e = end == null ? s : Math.trunc(end);
  const where = k === 'ins' || e <= s ? String(s) : `${s}-${e}`;
  const len = length == null ? (k === 'snv' ? 1 : Math.max(0, e - s)) : length;
  const pair = k === 'snv' || k === 'mnv' ? normalizeAlleles(alleles) : null;
  const seq = k === 'ins' && len < EXACT_BELOW_BP ? normalizeInserted(inserted, len) : null;
  return `${canonicalChrom(chrom)}|${k}|${where}|${lengthBucket(len)}${pair ? `|${pair.join('/')}` : ''}${seq ? `|+${seq}` : ''}`;
}

// ── Records and matching ─────────────────────────────────────────────────────

export interface VariantRecord {
  source: VariantSource;
  chrom: string;
  kind: string;
  start: number;
  end: number;
  length?: number | null;
  id?: string | null;
  dataset?: string | null;
  hap?: string | null;
  /** A SNV's two alleles (a SNP scan's call), when known. */
  alleles?: readonly string[] | null;
  /** A small insertion's inserted bases (a SNP scan's consensus, a lift difference's ALT, a var layer's VCF ALT). */
  inserted?: string | null;
  /** A substitution's ALT bases when its reference bases are not known (a lift SNV without the target FASTA). */
  alt_bases?: string | null;
  alias?: Record<string, unknown>;
}

export const recordKey = (r: VariantRecord) => variantKey(r.chrom, r.kind, r.start, r.end, r.length ?? null, r.alleles ?? null, r.inserted ?? null);

/** A record's own scope in a key: its dataset (and haplotype), else its source. */
export function keyScope(r: VariantRecord): string {
  const scope = String(r.dataset || r.source || '');
  return r.hap ? `${scope}:${r.hap}` : scope;
}

/**
 * A group's key from its representative: `recordKey`, with the group's known inserted bases (a `match` group joining
 * unknown and known ones) and, for a small insertion of unknown bases kept apart (`separate`), its own scope
 * `|@<dataset>`. Never depends on records outside the group (services/variant_identity.py group_key).
 */
export function groupKey(rep: VariantRecord, members: readonly VariantRecord[], options?: Partial<MatchOptions>): string {
  const o = { ...MATCH_DEFAULTS, ...(options ?? {}) };
  const kind = normalizeKind(rep.kind);
  let seq = insertedOf(rep);
  if (kind === 'ins' && seq == null) {
    const known = new Set(members.map(insertedOf).filter((x): x is string => Boolean(x)));
    seq = known.size === 1 ? [...known][0] : null;
  }
  let pair: readonly string[] | null = kind === 'snv' || kind === 'mnv' ? normalizeAlleles(rep.alleles) : null;
  let alt: string | null = null;
  if ((kind === 'snv' || kind === 'mnv') && !pair) {
    // (Codex audit 63 D-3: a representative of unknown alleles takes the group's one known pair.)
    const known = new Set(members.map(m => normalizeAlleles(m.alleles)).filter((p): p is string[] => Boolean(p)).map(p => p.join('/')));
    pair = known.size === 1 ? [...known][0].split('/') : null;
    if (!pair) {
      // ... else the group's one known ALT (m1 #12): MAT >C and PAT >G at one base are two keys
      const alts = new Set(members.map(altOf).filter((x): x is string => Boolean(x)));
      alt = alts.size === 1 ? [...alts][0] : null;
    }
  }
  let key = variantKey(rep.chrom, kind, rep.start, rep.end, rep.length ?? null, pair, seq);
  if (alt) key += `|>${alt}`;
  if (kind === 'ins' && seq == null && o.unknown_insertion === 'separate' && alleleLen(rep, kind) < o.sv_floor_bp) key += `|@${keyScope(rep)}`;
  return key;
}

/** Small insertions whose bases one side does not know: kept apart (`separate`) or one variant by anchor and length (`match`). */
export type UnknownInsertion = 'separate' | 'match';
export interface MatchOptions { d_match: number; min_allele_fraction: number; min_reciprocal: number; match_length: boolean; sv_floor_bp: number;
  unknown_insertion: UnknownInsertion }
export const MATCH_DEFAULTS: Readonly<MatchOptions> = Object.freeze({ d_match: D_MATCH, min_allele_fraction: MIN_ALLELE_FRACTION,
  min_reciprocal: MIN_RECIPROCAL, match_length: true, sv_floor_bp: SV_FLOOR_BP, unknown_insertion: 'separate' as UnknownInsertion });

/** The bp an allele must reach to be `fraction` of `alleleBp`, rounded up (carriers.py's allele_need). */
export function alleleNeed(alleleBp: number, fraction: number): number {
  return Math.max(1, Math.ceil(fraction * alleleBp - 1e-9));
}

export function lengthsAgree(a: number | null | undefined, b: number | null | undefined, fraction = MIN_ALLELE_FRACTION): boolean {
  const [lo, hi] = [Math.max(0, Math.trunc(a ?? 0)), Math.max(0, Math.trunc(b ?? 0))].sort((x, y) => x - y);
  return hi === 0 || lo >= alleleNeed(hi, fraction);
}

function reciprocal(a0: number, a1: number, b0: number, b1: number, frac: number): boolean {
  const ov = Math.min(a1, b1) - Math.max(a0, b0);
  return ov > 0 && ov >= frac * (a1 - a0) && ov >= frac * (b1 - b0);
}

function alleleLen(r: VariantRecord, kind: VariantKind): number {
  if (r.length != null) return Math.max(0, Math.trunc(r.length));
  return kind === 'snv' ? 1 : Math.max(0, Math.trunc(r.end) - Math.trunc(r.start));
}

function insertedOf(r: VariantRecord): string | null {
  return normalizeKind(r.kind) === 'ins' ? normalizeInserted(r.inserted, alleleLen(r, 'ins')) : null;
}

function allelesAgree(x: unknown, y: unknown): boolean {
  const px = normalizeAlleles(x), py = normalizeAlleles(y);
  return !px || !py || px.join('/') === py.join('/');
}

/** A substitution's ALT bases when they are all that is known of its alleles (a lift SNV without its target bases). */
function altOf(r: VariantRecord): string | null {
  const k = normalizeKind(r.kind);
  if ((k !== 'snv' && k !== 'mnv') || normalizeAlleles(r.alleles)) return null;
  return r.alt_bases ? String(r.alt_bases).toUpperCase() : null;
}

/** Known ALTs and known pairs ('A/G') that can be one substitution: one ALT at most, inside every pair. */
function altFits(alts: ReadonlySet<string>, pairs: ReadonlySet<string>): boolean {
  return alts.size <= 1 && [...alts].every(a => [...pairs].every(p => p.split('/').includes(a)));
}

export function sameVariant(a: VariantRecord, b: VariantRecord, options?: Partial<MatchOptions>): boolean {
  const o = { ...MATCH_DEFAULTS, ...(options ?? {}) };
  if (canonicalChrom(a.chrom) !== canonicalChrom(b.chrom)) return false;
  const ka = normalizeKind(a.kind), kb = normalizeKind(b.kind);
  if (ka !== kb) return false;
  if (a.source === b.source && (a.dataset ?? null) === (b.dataset ?? null) && (a.hap ?? null) === (b.hap ?? null)) return false;
  const [a0, a1, b0, b1] = [a.start, a.end, b.start, b.end].map(Math.trunc);
  if (alleleLen(a, ka) < o.sv_floor_bp && alleleLen(b, kb) < o.sv_floor_bp) {
    // below the SV floor: the variant is its position, allele length and (when both know them) alleles
    if (a0 !== b0 || a1 !== b1 || alleleLen(a, ka) !== alleleLen(b, kb)) return false;
    if (ka === 'ins') {
      const x = insertedOf(a), y = insertedOf(b);
      if (x == null || y == null) return o.unknown_insertion === 'match';
      return sameInserted(x, y);
    }
    if (!allelesAgree(a.alleles, b.alleles)) return false;
    const alts = new Set([altOf(a), altOf(b)].filter((x): x is string => Boolean(x)));
    const pairs = new Set([normalizeAlleles(a.alleles), normalizeAlleles(b.alleles)].filter((p): p is string[] => Boolean(p)).map(p => p.join('/')));
    return altFits(alts, pairs);
  }
  if (ka === 'ins' || (a1 <= a0 && b1 <= b0)) {
    if (Math.abs(a0 - b0) > o.d_match) return false;
    return !o.match_length || lengthsAgree(a.length, b.length, o.min_allele_fraction);
  }
  if (a1 <= a0 || b1 <= b0) return false;
  return reciprocal(a0, a1, b0, b1, o.min_reciprocal);
}

const SOURCE_RANK: Record<string, number> = { sv: 0, diff: 1, graph: 2, snp: 3 };
const cmpStr = (x: string, y: string) => (x < y ? -1 : x > y ? 1 : 0);
function repOrder(a: VariantRecord, b: VariantRecord): number {
  return (SOURCE_RANK[a.source] ?? 9) - (SOURCE_RANK[b.source] ?? 9) || a.start - b.start || a.end - b.end
    || (a.length ?? 0) - (b.length ?? 0) || cmpStr(String(a.dataset ?? ''), String(b.dataset ?? '')) || cmpStr(String(a.id ?? ''), String(b.id ?? ''));
}

export interface VariantGroup {
  variantKey: string; kind: VariantKind; chrom: string; start: number; end: number; length: number;
  /** false: no other record matched this one ("not matched"). */
  matched: boolean;
  records: VariantRecord[];
}

/** Records joined into variants (single linkage over `sameVariant`, independent of input order; never two records of one
 * source in one dataset and haplotype in one variant, even through a third). */
export function groupVariants(records: VariantRecord[], options?: Partial<MatchOptions>): VariantGroup[] {
  const recs = [...records].sort(repOrder);
  const parent = recs.map((_, i) => i);
  const find = (i: number): number => { while (parent[i] !== i) { parent[i] = parent[parent[i]]; i = parent[i]; } return i; };
  const sig = (r: VariantRecord) => JSON.stringify([r.source, r.dataset ?? null, r.hap ?? null]);
  const sigs = recs.map(r => new Set([sig(r)]));
  const pairs = recs.map(r => { const p = normalizeAlleles(r.alleles); return new Set(p ? [p.join('/')] : []); });
  const seqs = recs.map(r => { const q = insertedOf(r); return new Set(q ? [q] : []); });
  const alts = recs.map(r => { const x = altOf(r); return new Set(x ? [x] : []); });
  for (let i = 0; i < recs.length; i++) {
    for (let j = i + 1; j < recs.length; j++) {
      if (!sameVariant(recs[i], recs[j], options)) continue;
      const ri = find(i), rj = find(j);
      // never two records of one source in one dataset (and haplotype) in one variant, even through a third, nor two
      // different allele pairs (A/G and A/T joined through a record that knows none)
      if (ri === rj || [...sigs[rj]].some(x => sigs[ri].has(x))) continue;
      if (pairs[ri].size && pairs[rj].size && [...pairs[rj]].some(x => !pairs[ri].has(x))) continue;
      // nor two different inserted sequences (+T and +G joined through an insertion of unknown bases)
      if ([...seqs[ri]].some(x => [...seqs[rj]].some(y => !sameInserted(x, y)))) continue;
      // nor a substitution's known ALT with another ALT or a pair without it (m1 #12)
      if (!altFits(new Set([...alts[ri], ...alts[rj]]), new Set([...pairs[ri], ...pairs[rj]]))) continue;
      const lo = Math.min(ri, rj), hi = Math.max(ri, rj);
      parent[hi] = lo;
      for (const x of sigs[hi]) sigs[lo].add(x);
      for (const x of pairs[hi]) pairs[lo].add(x);
      for (const x of seqs[hi]) seqs[lo].add(x);
      for (const x of alts[hi]) alts[lo].add(x);
    }
  }
  const groups = new Map<number, VariantRecord[]>();
  recs.forEach((r, i) => { const g = find(i); groups.set(g, [...(groups.get(g) ?? []), r]); });
  const out: VariantGroup[] = [...groups.values()].map(members => {
    const rep = members[0];
    return { variantKey: groupKey(rep, members, options), kind: normalizeKind(rep.kind), chrom: canonicalChrom(rep.chrom), start: Math.trunc(rep.start),
      end: Math.trunc(rep.end), length: Math.trunc(rep.length ?? 0), matched: members.length > 1, records: members };
  });
  // Two variants never share a key (a corner of unknown_insertion 'match'): each adds its representative's dataset
  // (or source), and a number if that is not enough.
  const seen = new Map<string, number>();
  for (const g of out) seen.set(g.variantKey, (seen.get(g.variantKey) ?? 0) + 1);
  const taken = new Set([...seen].filter(([, n]) => n === 1).map(([k]) => k));
  for (const g of out.filter(x => (seen.get(x.variantKey) ?? 0) > 1).sort((x, y) => repOrder(x.records[0], y.records[0]))) {
    const rep0 = g.records[0];
    const base = `${g.variantKey}|@${rep0.dataset || rep0.source}`;
    let key = base;
    for (let n = 2; taken.has(key); n++) key = `${base}#${n}`;
    taken.add(key);
    g.variantKey = key;
  }
  return out.sort((a, b) => cmpStr(a.chrom, b.chrom) || a.start - b.start || a.end - b.end || cmpStr(a.kind, b.kind) || cmpStr(a.variantKey, b.variantKey));
}

// ── Response types: POST /api/variants/carriers and /api/variants/find ──────

export type CarrierStatus = 'carrier' | 'non_carrier' | 'not_covering' | 'conflicting' | 'ambiguous' | 'other_allele';
export type CarrierSource = 'native' | 'lifted' | 'graph';
export type CarrierCounts = Record<CarrierStatus, number>;

export interface CarrierRead { dataset_id: string; id: string; status: CarrierStatus; tier?: string; raw: unknown; excluded?: boolean;
  hap?: string | null; path?: string; read?: string; evidence?: string | null }

export interface CarriersResponse {
  source: CarrierSource;
  rule: 'sv_events' | 'lift_difference_reads' | 'graph_carriers';
  variant: { variantKey: string; kind: VariantKind; chrom: string; start: number; end: number; length: number; alias: Record<string, unknown>; zygosity?: string };
  policy: EvidencePolicy;
  policy_applies: Record<keyof EvidencePolicy, boolean>;
  statuses: CarrierStatus[];
  counts: CarrierCounts;
  tiers: Record<string, number>;
  datasets: Array<{ dataset_id: string; counts: CarrierCounts; tiers: Record<string, number>; raw: Record<string, number>; capped?: boolean;
    paths?: Array<Record<string, unknown>> }>;
  raw: Record<string, unknown>;
  reads?: CarrierRead[];
  notes: string[];
  cached: boolean;
}

export type FindKindTag = 'snps' | 'indels' | 'svs' | 'insertions' | 'differences' | 'bubbles';
export type FindCellStatus = 'not_scanned' | 'not_called' | 'lifted_not_scanned' | 'not_lifted' | 'no_difference' | 'no_feature'
  | 'not_bound' | 'no_graph' | 'host_only' | 'too_wide' | 'not_counted' | 'not_applicable' | 'error';
export type FindCell = { status: FindCellStatus; message?: string }
  | { carriers: number; n: number; from: string; maf?: number; tiers?: Record<string, number>; counts?: CarrierCounts; observed?: boolean;
    capped?: boolean; zygosity?: string; haps?: Array<string | null>;
    /** The rule the cell was counted by when it is not the dataset's own record's (variant_find.py, Codex audit 63 G3
     *  #4 / #5): an inferred native count's t/ref/len (/ref_end), a lift item's id and its own target span. */
    spec?: { t?: 'I' | 'D'; ref?: number; len?: number; ref_end?: number; item_id?: string; pos?: number; end?: number };
    /** SV cluster cells: the cluster's own informative reads (without the tiers the policy adds). */
    informative?: number;
    /** SNP cells: the call's alleles and whether it passes every filter. */
    alleles?: string[]; alt?: string | null; ref?: string | null; variant_kind?: string; length?: number; passes?: boolean };

export interface FindRow {
  variantKey: string; kind: VariantKind; chrom: string; start: number; end: number; length: number; matched: boolean;
  seen_as: VariantSource[];
  aliases: Array<{ source: VariantSource; id?: string | null; dataset?: string | null } & Record<string, unknown>>;
  findKinds: FindKindTag[];
  /** cells[datasetId][source]: counts, or why there are none. */
  cells: Record<string, Partial<Record<VariantSource | 'all', FindCell>>>;
}

export interface FindResponse {
  region: { chrom: string; start: number; end: number };
  policy: EvidencePolicy;
  match: MatchOptions;
  kinds: FindKindTag[];
  kind_counts: Record<FindKindTag, number>;
  datasets: Array<{ dataset_id: string; label: string; kind: 'native' | 'lifted' | 'other';
    sources: Record<string, { status: string; message?: string } & Record<string, unknown>> }>;
  graph: { status: string; message?: string } & Record<string, unknown>;
  rows: FindRow[];
  max_counts: number;
  counted: number;
}

/** Whether a Find cell holds counts (else it says why there are none). */
export const cellHasCounts = (c: FindCell | undefined): c is Extract<FindCell, { carriers: number }> =>
  Boolean(c && typeof (c as { carriers?: unknown }).carriers === 'number');
