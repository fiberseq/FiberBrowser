/**
 * Which Find row a saved variant ref is (Codex r3 HIGH 1), whatever else is pooled now. One order everywhere (Find's
 * ticks and focus highlight, Inspect's card, the footer's Compare ›; browser_client.py `_resolve_find_row` is the twin):
 *
 * 1. exact alias: one of the ref's own records (its `aliases`: source, dataset, haplotype, id, as Find listed them when
 *    the ref was made; or the ref's own id for an SV cluster, a SNP call or a lift difference of its dataset) is in the row;
 * 2. the ref's variantKey, when no row holds one of its aliases (keys do not depend on the pool: variant_identity.py);
 * 3. an older key (a 3.2.0 migration's, an earlier 3.2.1 build's): rows of the same chromosome, kind, position and
 *    length whose bases, alleles and dataset scope do not contradict the key's (and the ref's dataset); taken only when
 *    exactly one row fits.
 *
 * SNP ids: a call of a small insertion whose bases are known carries them, `<pos>:ins:ref/+1:T` (services/snp_scan.py);
 * a 3.2.0 id `<pos>:ins:ref/+1` is the same call of the same dataset.
 */
import type { FeatureRef } from '../../stores/featureStore';
import { canonicalChrom, parseSnpId, type FindRow, type ParsedSnpId, type VariantSource } from './variantIdentity';

/** One record of a variant, as a ref keeps it: its source, dataset, haplotype and id. */
export interface RefAlias { source: VariantSource; dataset: string | null; id: string; hap?: string | null;
  registration_id?: string; revisions?: unknown; target?: unknown }

type Ref = FeatureRef & { variantKey?: string; aliases?: RefAlias[] };
type Alias = FindRow['aliases'][number];

const dsOf = (a: Alias) => (a.dataset ?? (a as { datasetId?: string | null }).datasetId ?? null) as string | null;

/** A row's records as a ref keeps them. */
export function refAliasesOfRow(row: Pick<FindRow, 'aliases'>): RefAlias[] {
  return row.aliases.filter(a => a.id != null && a.id !== '').map(a => ({ source: a.source, dataset: dsOf(a), id: String(a.id),
    ...(a.hap != null ? { hap: String(a.hap) } : {}),
    // a graph insertion's registration, revisions and target binding: Compare reconstructs its graph from the ref
    // (Codex audit 63 D-7)
    ...(a.source === 'graph' && a.registration_id ? { registration_id: String(a.registration_id), revisions: a.revisions ?? null,
      ...(a.target != null ? { target: a.target } : {}) } : {}) }));
}

/** The bases a SNP id carries (`<pos>:ins:ref/+1:T` → T), or null (a SNV, an indel of unknown bases, a 3.2.0 id). */
export function snpIdInserted(id: string | null | undefined): string | null {
  const parts = String(id ?? '').split(':');
  return parts.length === 4 && parts[1] === 'ins' && /^[ACGTYR]+$/.test(parts[3]) ? parts[3] : null;
}

/** The SNP id without its bases (the 3.2.0 id of the same call). */
export const snpIdBase = (id: string) => (snpIdInserted(id) ? id.split(':').slice(0, 3).join(':') : id);

/** Whether a saved SNP id names this call: equal, or a 3.2.0 id (no bases) of the same position, kind and alleles. */
export function snpIdNames(saved: string, id: string): boolean {
  return saved === id || (!snpIdInserted(saved) && snpIdBase(id) === saved);
}

/** Saved SNP ids with each 3.2.0 insertion id (no bases) naming exactly one of `snps` replaced by that call's id
 *  (duplicates dropped); null when nothing changes. */
export function migrateSnpIds(saved: readonly string[], snps: ReadonlyArray<{ id: string }>): string[] | null {
  let changed = false;
  const out: string[] = [];
  for (const id of saved) {
    const named = snpIdInserted(id) || snps.some(s => s.id === id) ? [] : snps.filter(s => snpIdNames(id, s.id));
    const next = named.length === 1 ? named[0].id : id;
    if (next !== id) changed = true;
    if (!out.includes(next)) out.push(next);
    else changed = true;
  }
  return changed ? out : null;
}

/** The SNP id a var-snp ref stands for ("snp:<dataset>:<chrom>:<id>"). */
function snpIdOf(f: FeatureRef): string | null {
  const m = /^snp:[^:]*:[^:]*:(.+)$/.exec(f.id);
  return m ? m[1] : null;
}

const SOURCE_OF: Record<string, VariantSource> = { sv: 'sv', 'var-snp': 'snp', 'var-diff': 'diff', 'graph-bubble': 'graph' };

/** The ref's own records: what its kind and id say first (the record it names: an SV cluster, a SNP call, a
 *  difference, a graph feature), then its saved aliases (the rest of its row when it was made). */
function ownAliases(f: Ref): RefAlias[] {
  const named = namedAlias(f);
  const saved = Array.isArray(f.aliases) ? f.aliases : [];
  return [...named, ...saved.filter(a => !named.some(n => n.source === a.source && n.dataset === a.dataset && n.id === a.id))];
}

/** The record a ref names by its kind, dataset and id. */
function namedAlias(f: Ref): RefAlias[] {
  const source = SOURCE_OF[f.kind as string];
  if (!source) return [];
  if (source === 'sv') return f.datasetId ? [{ source, dataset: f.datasetId, id: f.id }] : [];
  if (source === 'snp') {
    const id = snpIdOf(f);
    const ds = f.datasetId ?? (f.hubHit as { datasets?: string[] } | undefined)?.datasets?.[0] ?? /^snp:([^:]*):/.exec(f.id)?.[1] ?? null;
    return id ? [{ source, dataset: ds, id }] : [];
  }
  // (A difference ref made by an older build names the variant's key, not its record.)
  if (source === 'diff' && f.datasetId) return [{ source, dataset: f.datasetId, id: f.id }];
  if (source === 'graph' && f.id && !f.id.includes('|')) return [{ source, dataset: null, id: f.id }];
  return [];
}

function holds(row: Pick<FindRow, 'aliases'>, own: readonly RefAlias[]): boolean {
  return row.aliases.some(a => own.some(o => o.source === a.source && (o.dataset ?? null) === dsOf(a)
    && (o.hap == null || a.hap == null || String(o.hap) === String(a.hap))
    && (o.source === 'snp' ? snpIdNames(o.id, String(a.id ?? ''))
      : o.source === 'sv' ? o.id === String(a.id ?? '') || o.id === `${a.t}:${a.ref}:${a.len}`
        : o.id === String(a.id ?? ''))));
}

/** Whether a ref and a row are on one chromosome (Codex audit 63 D-6: a local id, `I:1000:100` or a SNP id, names
 *  another variant on another chromosome). Unknown on either side: not contradicted. */
export function sameRefChrom(f: Pick<FeatureRef, 'chrom'>, row: { chrom?: string | null }): boolean {
  return !f.chrom || !row.chrom || canonicalChrom(f.chrom) === canonicalChrom(row.chrom);
}

/** Whether the row holds one of the ref's own records (on the ref's chromosome). */
export function rowHasRefAlias(f: Ref, row: Pick<FindRow, 'aliases'> & { chrom?: string | null }): boolean {
  const own = ownAliases(f);
  return own.length > 0 && sameRefChrom(f, row) && holds(row, own);
}

/** Whether a ref carries records of its own to resolve by (then a row without them is another variant's). */
export const refHasAliases = (f: Ref) => ownAliases(f).length > 0;

interface ParsedKey { base: string; seq: string | null; scope: string | null; alleles: string | null; alt: string | null }

/** A variantKey's parts: `chrom|kind|where|bucket` and its suffixes (`+SEQ`, `@scope`, `A/G`, `>ALT`, `#n`). */
export function parseKeyParts(key: string): ParsedKey | null {
  const parts = key.split('|');
  if (parts.length < 4) return null;
  const out: ParsedKey = { base: parts.slice(0, 4).join('|'), seq: null, scope: null, alleles: null, alt: null };
  for (const p of parts.slice(4)) {
    if (p.startsWith('+')) out.seq = p.slice(1);
    else if (p.startsWith('@')) out.scope = p.slice(1).replace(/#\d+$/, '');
    else if (p.startsWith('>')) out.alt = p.slice(1);
    else if (p.includes('/')) out.alleles = p;
  }
  return out;
}

/** Rows an older key (and the ref's dataset) may be: same base, no contradicting bases, alleles or scope. */
export function legacyKeyRows<R extends Pick<FindRow, 'variantKey' | 'aliases'>>(f: Ref, rows: readonly R[]): R[] {
  const k = f.variantKey ? parseKeyParts(f.variantKey) : null;
  if (!k) return [];
  return rows.filter(r => {
    const p = parseKeyParts(r.variantKey);
    if (!p || p.base !== k.base) return false;
    // (A key with bases is never a row of unknown bases: identity is not claimed without them.)
    if (k.seq && k.seq !== p.seq) return false;
    if (k.alleles && p.alleles && k.alleles !== p.alleles) return false;
    // (a substitution known only by its ALT, m1 #12: never another ALT, nor a pair without it)
    if (k.alt && ((p.alt && p.alt !== k.alt) || (p.alleles && !p.alleles.split('/').includes(k.alt)))) return false;
    if (p.alt && k.alleles && !k.alleles.split('/').includes(p.alt)) return false;
    const datasets = new Set(r.aliases.map(dsOf).filter(Boolean));
    if (k.scope) {
      const [ds, hap] = k.scope.split(':');
      if (!datasets.has(ds) && !r.aliases.some(a => a.source === ds)) return false;
      if (hap && !r.aliases.some(a => dsOf(a) === ds && String(a.hap ?? '') === hap)) return false;
    }
    const want = f.datasetId ? [f.datasetId] : ownAliases(f).map(o => o.dataset).filter((d): d is string => Boolean(d));
    if (want.length && (f.kind as string) !== 'graph-bubble' && !want.some(d => datasets.has(d))) return false;
    return true;
  });
}

/**
 * The row a ref is (steps 1-3 above), or null. `sameSv`: the SV row's jitter rule for an SV ref (an alias of its
 * dataset within the rule is its cluster).
 */
export function resolveRefRow<R extends FindRow>(f: Ref, rows: readonly R[], sameSv?: (f: FeatureRef, a: Alias) => boolean): R | null {
  // Only rows on the ref's chromosome (Codex audit 63 D-6): an exact alias is a local id.
  rows = rows.filter(r => sameRefChrom(f, r));
  // The record the ref names first (a row that split since: the part holding it), then the rest of its saved records.
  const named = namedAlias(f);
  const exact = (named.length ? rows.find(r => holds(r, named)) : undefined)
    ?? rows.find(r => rowHasRefAlias(f, r))
    ?? (sameSv && (f.kind as string) === 'sv' ? rows.find(r => r.aliases.some(a => a.source === 'sv' && sameSv(f, a))) : undefined);
  if (exact) return exact;
  // A ref with records of its own that no row holds: its key only names this variant when no row holds them. A ref
  // naming a SNP call takes only a row of that call's geometry: a key saved before the insertion convention moved
  // (anchor -> boundary, audit 63 D-1) can be a neighbour's key now (audit 63 Codex m1 #3).
  const snp = refSnp(f);
  const fits = (r: R) => !snp || snpRowFits(snp, r);
  if (f.variantKey) {
    const byKey = rows.find(r => r.variantKey === f.variantKey && fits(r));
    if (byKey) return byKey;
    const legacy = legacyKeyRows(f, rows).filter(fits);
    if (legacy.length === 1) return legacy[0];
  }
  return null;
}

/** The SNP call a ref names (its own SNP record's id, decoded), if any. */
function refSnp(f: Ref): ParsedSnpId | null {
  const own = ownAliases(f).find(a => a.source === 'snp' && a.id);
  return own ? parseSnpId(own.id) : null;
}

/** Whether a row has a SNP call's geometry: its kind, position (an insertion's boundary) and length, and no other
 *  inserted bases in its key. */
export function snpRowFits(p: ParsedSnpId, row: Pick<FindRow, 'kind' | 'start' | 'length' | 'variantKey'>): boolean {
  const kinds = p.kind === 'snv' ? ['snv', 'mnv'] : [p.kind];
  if (!kinds.includes(row.kind)) return false;
  if (row.start !== (p.kind === 'ins' ? p.boundary : p.pos)) return false;
  if (p.kind !== 'snv' && row.length != null && row.length !== p.length) return false;
  const seq = /\|\+([ACGTYR]+)(?:\||$)/.exec(row.variantKey ?? '')?.[1];
  return !(p.inserted && seq && seq !== p.inserted);
}
