/**
 * Variants › Find as one pooled table (3.2.1 V3, design §2.2, mock 02): the model behind it, from the server's merge
 * (`POST /api/variants/find`, services/variant_find.py). Pure functions only (findModel.test.ts):
 *
 * - the pool: every open BAM and live-lift dataset shown in a read panel, and bigBed datasets with FiberHMM var / sv
 *   layers (a sample's aligned and lifted datasets are separate columns), on the selected panel's reference: panels on
 *   a reference of their own pool together, on it; insert-expanded Carriers are not of this view;
 * - rows: one per variant (the server's identity groups), a label ("INS +296 bp", "SNP C/T"), "seen as" badges and
 *   "not matched" where the identity layer left a variant alone;
 * - a cell per dataset: the carrier share (SVs, differences, graph bubbles) or the MAF (SNPs) with n, or why there is
 *   none ("not scanned", "— (lifted: not scanned)"), never left out;
 * - kind chips (a kind appears when a dataset that can supply it is open, or rows of it are listed);
 * - each row's selection ref (tick → `selectedFeatures`) and its Δ / q feature (the hub's findDeltaQ.ts: per-read
 *   states through a browser hub hit, so no new statistics).
 */
import type { FeatureRef } from '../../stores/featureStore';
import type { HubSelected } from '../hub/hubState';
import type { FindFeature } from '../hub/findDeltaQ';
import { svFeatureRef, type SvLike } from './svFeatures';
import { hasVariantLayers } from '../fiberhmmLayers/model';
import {
  cellHasCounts, parseSnpId, type FindCell, type FindKindTag, type FindResponse, type FindRow, type VariantSource,
} from './variantIdentity';
import type { FindKind, VariantRef } from './variantsState';
import { refAliasesOfRow, resolveRefRow, snpIdInserted } from './variantRefIdentity';

/** The hub set Find's own refs belong to (per-read states through services/hub/provider_states.py). */
export const FIND_HUB_SET = 'browser:variants-find';
/** Δ / q for at most this many rows (the first in table order); a parameter: each row is one per-read state column. */
export const FIND_DELTA_Q_MAX_FEATURES = 200;
/** Rows drawn at most (zoom in for the rest), as the 3.2.0 SNP table. */
export const FIND_MAX_ROWS = 400;

export type PoolKind = 'native' | 'lifted' | 'other';

export interface PoolDataset { id: string; label: string; kind: PoolKind; colour?: string | null }

// ── Kinds ───────────────────────────────────────────────────────────────────

export const FIND_KIND_LABELS: Record<FindKind, string> = {
  all: 'All', snps: 'SNPs', indels: 'Indels', svs: 'SVs', insertions: 'Insertions', differences: 'Differences', bubbles: 'Graph bubbles',
};

export const FIND_KIND_TITLES: Record<FindKind, string> = {
  all: 'Every variant in view, from every source',
  snps: 'SNPs from the reads (the SNP scan of each aligned dataset)',
  indels: 'Small insertions and deletions (under 50 bp)',
  svs: 'Deletions and insertions of the SV row (50 bp or more), with their carriers',
  insertions: 'Insertions (any source), to inspect one',
  differences: "Live-lift differences: the lifted assembly's differences from the reference",
  bubbles: 'Graph bubbles of a registered graph package covering this view',
};

/** The chips shown: All, then each kind whose source exists here (a dataset that can supply it, or rows of it). */
export function kindChips(pool: PoolDataset[], response: FindResponse | null): Array<{ key: FindKind; label: string; count: number | null; title: string }> {
  const native = pool.some(d => d.kind === 'native');
  const lifted = pool.some(d => d.kind === 'lifted');
  const counts = response?.kind_counts;
  const graph = response?.graph?.status === 'computed' || (counts?.bubbles ?? 0) > 0;
  const offered: Record<FindKindTag, boolean> = {
    snps: native || (counts?.snps ?? 0) > 0,
    indels: native || (counts?.indels ?? 0) > 0,
    svs: native || (counts?.svs ?? 0) > 0,
    insertions: native || lifted || graph,
    differences: lifted || (counts?.differences ?? 0) > 0,
    bubbles: graph,
  };
  const tags: FindKindTag[] = ['snps', 'indels', 'svs', 'insertions', 'differences', 'bubbles'];
  return [
    { key: 'all', label: FIND_KIND_LABELS.all, count: response ? response.rows.length : null, title: FIND_KIND_TITLES.all },
    ...tags.filter(t => offered[t]).map(t => ({ key: t as FindKind, label: FIND_KIND_LABELS[t], count: counts ? counts[t] ?? 0 : null, title: FIND_KIND_TITLES[t] })),
  ];
}

export function rowsOfKind(rows: FindRow[], kind: FindKind): FindRow[] {
  return kind === 'all' ? rows : rows.filter(r => r.findKinds.includes(kind as FindKindTag));
}

// ── Labels ──────────────────────────────────────────────────────────────────

/** "296 bp", "1.2 kb". */
export function sizeText(bp: number): string {
  return bp >= 1000 ? `${(bp / 1000).toFixed(1).replace(/\.0$/, '')} kb` : `${bp.toLocaleString()} bp`;
}

const firstCell = (row: FindRow, source: VariantSource) => {
  for (const cells of Object.values(row.cells)) {
    const c = cells[source];
    if (cellHasCounts(c)) return c;
  }
  return undefined;
};

const aliasOf = (row: FindRow, source: VariantSource, dataset?: string) =>
  row.aliases.find(a => a.source === source && (dataset === undefined || a.dataset === dataset));

/** "INS +296 bp", "DEL 1.2 kb", "SNP C/T", "Replacement 18→240 bp". */
/** What sets a small insertion apart from another at its position (its key's tail): its bases (`|+TTT`), else the
 *  haplotype an unknown-base record is kept apart by (`|@<dataset>:<hap>`). */
function insertionDetail(row: FindRow): string {
  const tail = row.variantKey.split('|').slice(4);
  const bases = tail.find(t => t.startsWith('+'))?.slice(1);
  if (bases) return ` (+${bases.length > 12 ? `${bases.slice(0, 12)}…` : bases})`;
  const scope = tail.find(t => t.startsWith('@'));
  const hap = row.aliases.map(a => (typeof a.hap === 'string' ? a.hap : '')).find(h => h && scope?.endsWith(`:${h}`)) ?? '';
  return hap ? ` · ${hap}` : '';
}

export function rowLabel(row: FindRow): string {
  const len = row.length;
  switch (row.kind) {
    case 'snv': {
      const c = firstCell(row, 'snp');
      // (else a lift difference's bases: its ref and ALT, or the ALT alone, audit 63 Codex m1 #12)
      const d = aliasOf(row, 'diff');
      const ref = c?.ref ?? c?.alleles?.[0] ?? (typeof d?.ref === 'string' ? d.ref : undefined);
      const alt = c?.alt ?? c?.alleles?.[1] ?? (typeof d?.alt === 'string' ? d.alt : undefined);
      return ref && alt ? `SNP ${ref}/${alt}` : alt ? `SNP >${alt}` : 'SNP';
    }
    case 'mnv': return `MNV ${sizeText(len)}`;
    case 'ins': return `INS +${sizeText(len)}${insertionDetail(row)}`;
    case 'del': return `DEL ${sizeText(len)}`;
    case 'rep': {
      const d = aliasOf(row, 'diff');
      const ref = Number(d?.ref_bp), alt = Number(d?.alt_bp);
      return Number.isFinite(ref) && Number.isFinite(alt) && (ref || alt) ? `Replacement ${ref.toLocaleString()}→${alt.toLocaleString()} bp` : `Replacement ${sizeText(len)}`;
    }
    case 'inv': return `Inversion ${sizeText(len)}`;
    case 'cpx': return `Complex ${sizeText(len)}`;
    default: return 'Unresolved difference';
  }
}

/** "1,204,161" (1-based, as the browser shows positions). An insertion is between two bases: "1,204,160^1,204,161"
 *  (after its anchor 1,204,160, the base a SNP call names it by: one position in Find, Copy and the SNP channel,
 *  Codex audit 63 M1 #18). */
export const rowPosition = (row: FindRow) => (row.kind === 'ins' && row.end <= row.start && row.start > 0
  ? `${row.start.toLocaleString()}^${(row.start + 1).toLocaleString()}` : (row.start + 1).toLocaleString());

export const SEEN_AS: Record<VariantSource, { label: string; title: string; className: string }> = {
  sv: { label: 'SV', title: 'On the SV row: a deletion or insertion cluster in the reads', className: 'bg-violet-600 text-white' },
  snp: { label: 'SNP', title: 'In the SNP scan of the reads', className: 'bg-rose-600 text-white' },
  diff: { label: 'LIFT', title: 'A live-lift difference of the lifted assembly', className: 'bg-teal-700 text-white' },
  graph: { label: 'GRAPH', title: 'A bubble of a registered graph package', className: 'bg-stone-600 text-white' },
};

/**
 * Whether "not matched" says something for a row: another pooled dataset could have reported it by one of its sources
 * (an SV or SNP by another aligned dataset, a difference by another lifted one); a graph bubble is one record for all.
 */
export function couldMatch(row: FindRow, pool: PoolDataset[]): boolean {
  if (row.matched) return false;
  const own = new Set(row.aliases.map(a => a.dataset).filter(Boolean));
  return row.seen_as.some(src => (src === 'sv' || src === 'snp') ? pool.some(d => d.kind === 'native' && !own.has(d.id))
    : src === 'diff' ? pool.some(d => d.kind === 'lifted' && !own.has(d.id)) : false);
}

export const NOT_MATCHED_TITLE = 'No other source or dataset matched this variant by boundary and length (or overlap), so it is a row of its own.';

// ── Cells ───────────────────────────────────────────────────────────────────

export interface CellView {
  /** Counts: the share (carrier share, or MAF for a SNP) and n. */
  share?: number;
  n?: number;
  carriers?: number;
  source?: VariantSource;
  /** No counts: what the cell says ("not scanned"), and why (its title). */
  text?: string;
  status?: string;
  title: string;
  /** A SNP call failing a filter (Show failing). */
  failing?: boolean;
}

const STATUS_TEXT: Record<string, (lifted: boolean) => string> = {
  not_scanned: () => 'not scanned',
  lifted_not_scanned: () => '— (lifted: not scanned)',
  not_called: () => 'not called',
  not_lifted: () => '— (not lifted)',
  no_difference: () => '—',
  no_feature: () => '—',
  not_bound: () => '— (not on the graph)',
  no_graph: () => '— (no graph)',
  host_only: () => '— (host only)',
  too_wide: () => 'zoom in',
  not_counted: () => 'not counted',
  not_applicable: () => '—',
  error: () => 'not available',
};

const STATUS_TITLE: Record<string, string> = {
  not_scanned: 'Not computed: this dataset has no SNP scan of this view yet (Scan SNPs, or Auto)',
  lifted_not_scanned: 'Not computed: SNP scans and SV carriers read aligned reads; a lifted dataset is not scanned (its assembly differences and graph bubbles are)',
  not_called: 'Scanned: no SNP call here in this dataset with these filters',
  not_lifted: 'An aligned dataset has no assembly differences (its lifted twin does)',
  no_difference: 'The lifted assembly has no difference matching this variant',
  no_feature: 'No graph bubble matches this variant',
  not_bound: 'This dataset reads no path of the graph here',
  no_graph: 'No registered graph package covers this view',
  host_only: 'Live-lift maps and graph packages are read on the host computer only',
  too_wide: 'The view is wider than this source lists: zoom in',
  not_counted: 'Not counted: past the most counts one Find computes (max_counts); zoom in for fewer variants',
  not_applicable: 'This dataset has no source for this kind of variant',
  error: 'This source could not be read here',
};

/** The sources a dataset's cell is read from, in order: the first with counts is shown, else the first status. */
function cellOrder(row: FindRow, kind: PoolKind): VariantSource[] {
  const snpRow = row.kind === 'snv' || row.kind === 'mnv' || (row.seen_as.includes('snp') && !row.seen_as.includes('sv'));
  if (snpRow) return kind === 'lifted' ? ['snp', 'diff', 'graph'] : ['snp', 'sv', 'graph'];
  return kind === 'lifted' ? ['diff', 'graph', 'sv'] : ['sv', 'graph', 'diff'];
}

export function cellView(row: FindRow, dataset: PoolDataset, maxCounts?: number): CellView {
  const cells = row.cells[dataset.id] ?? {};
  const order = cellOrder(row, dataset.kind);
  for (const src of order) {
    const c = cells[src];
    if (!cellHasCounts(c)) continue;
    const share = src === 'snp' && typeof c.maf === 'number' ? c.maf : c.n ? c.carriers / c.n : undefined;
    const what = src === 'snp' ? 'minor-allele fraction' : 'carrier share';
    const tiers = c.tiers && src === 'sv' ? ` (${Object.entries(c.tiers).map(([k, v]) => `${v} ${k}`).join(', ')})` : '';
    return { share, n: c.n, carriers: c.carriers, source: src, failing: c.passes === false,
      title: `${dataset.label}: ${c.carriers.toLocaleString()} of ${c.n.toLocaleString()} reads${tiers} · ${what} ${share == null ? '—' : share.toFixed(2)}`
        + `${c.observed === false ? ' · counted at this variant (no cluster of its own here)' : ''}${c.passes === false ? ' · fails a filter' : ''}` };
  }
  const first = order.map(s => cells[s]).find((c): c is Extract<FindCell, { status: string }> => Boolean(c && 'status' in c))
    ?? (cells.all && 'status' in cells.all ? cells.all : undefined);
  if (!first) return { text: '—', status: 'none', title: `${dataset.label}: no source of this dataset lists this kind of variant` };
  const text = (STATUS_TEXT[first.status] ?? (() => '—'))(dataset.kind === 'lifted');
  let title = STATUS_TITLE[first.status] ?? first.status;
  if (first.status === 'not_counted' && maxCounts != null) title = title.replace('max_counts', `${maxCounts}`);
  return { text, status: first.status, title: `${dataset.label}: ${title}${first.message ? ` (${first.message})` : ''}` };
}

/** "0.51" (two decimals; "<0.01" for a small non-zero share). */
export function shareText(x: number | undefined): string {
  if (x == null || !Number.isFinite(x)) return '—';
  if (x > 0 && x < 0.005) return '<0.01';
  return x.toFixed(2);
}

// ── Pool ────────────────────────────────────────────────────────────────────

interface PanelLike { contentType?: string; datasetId?: string | null; genome?: string | null; altAllele?: unknown; collapsed?: boolean }
interface DatasetLike { id: string; data_type?: string; label?: string | null; color?: string | null;
  companion_layers?: Record<string, string[] | undefined> | null; layer_type?: string | null }

/** A BAM, or a bigBed dataset with FiberHMM var / sv layers (their SNP and SV requests answer from the layers, as
 *  3.2.0's SNPs and SVs tabs read them), is aligned ('native'); a live-lift dataset is lifted. */
export function poolKindOf(d: Pick<DatasetLike, 'data_type' | 'companion_layers' | 'layer_type'>): PoolKind {
  if (d.data_type === 'bam_livelift') return 'lifted';
  if (d.data_type === 'bam' || hasVariantLayers(d as Parameters<typeof hasVariantLayers>[0])) return 'native';
  return 'other';
}

/**
 * The pooled datasets, in panel order: every BAM, live-lift and FiberHMM-layer dataset shown in a read panel on
 * `genome` (the selected panel's reference; null: the main genome). Graph-bound ones are dataset panels too. Panels on
 * a reference of their own pool together, on it (their coordinates are that reference's). Not of this view: the
 * Carriers of an insertion opened with the insert expanded (a dataset of their own coordinates).
 */
export function poolDatasets(panels: PanelLike[], datasets: DatasetLike[], label: (d: DatasetLike) => string, genome: string | null = null): PoolDataset[] {
  const ids: string[] = [];
  for (const p of panels) {
    if (p.contentType !== 'dataset' || !p.datasetId || (p.genome || null) !== (genome || null) || p.altAllele) continue;
    if (!ids.includes(p.datasetId)) ids.push(p.datasetId);
  }
  return ids.map(id => datasets.find(d => d.id === id)).filter((d): d is DatasetLike => Boolean(d) && poolKindOf(d!) !== 'other')
    .map(d => ({ id: d.id, label: label(d), kind: poolKindOf(d), colour: d.color ?? null }));
}

// ── Selection refs ──────────────────────────────────────────────────────────

/** The native SV cluster a row stands for (its first aligned dataset's alias), if any. */
export function svAliasOf(row: FindRow, pool?: PoolDataset[]): (SvLike & { datasetId: string; end?: number; uncertainty?: [number, number];
  ref_len?: number; alt_len?: number; id: string }) | null {
  const svs = row.aliases.filter(a => a.source === 'sv' && a.dataset);
  const ordered = pool ? [...svs].sort((a, b) => pool.findIndex(d => d.id === a.dataset) - pool.findIndex(d => d.id === b.dataset)) : svs;
  const a = ordered[0];
  if (!a || (a.t !== 'I' && a.t !== 'D')) return null;
  const ref = Number(a.ref), len = Number(a.len);
  if (!Number.isFinite(ref) || !Number.isFinite(len)) return null;
  return { t: a.t as 'I' | 'D', ref, len, datasetId: String(a.dataset), id: String(a.id ?? `${a.t}:${ref}:${len}`),
    ...(typeof a.end === 'number' ? { end: a.end } : {}), ...(Array.isArray(a.uncertainty) ? { uncertainty: a.uncertainty as [number, number] } : {}),
    ...(typeof a.ref_len === 'number' ? { ref_len: a.ref_len } : {}), ...(typeof a.alt_len === 'number' ? { alt_len: a.alt_len } : {}) };
}

/** The SNP call a row stands for (its first aligned dataset's scan alias), if any. */
export function snpAliasOf(row: FindRow, pool?: PoolDataset[]): { datasetId: string; scanKey: string; id: string; pos: number } | null {
  const snps = row.aliases.filter(a => a.source === 'snp' && a.dataset && a.id);
  const ordered = pool ? [...snps].sort((a, b) => pool.findIndex(d => d.id === a.dataset) - pool.findIndex(d => d.id === b.dataset)) : snps;
  const a = ordered[0];
  if (!a) return null;
  // The call's own position (its id's: an insertion's anchor, the base before the row's boundary; Codex audit 63 D-1).
  const pos = typeof a.pos === 'number' ? a.pos : parseSnpId(a.id)?.pos ?? row.start;
  return { datasetId: String(a.dataset), scanKey: String(a.scan_key ?? ''), id: String(a.id), pos };
}

/** Where a SNP call's per-read states are read: its own position (the anchor for an insertion), not the row's boundary. */
function snpSpan(row: FindRow, snp: { pos: number; id: string }): { start: number; end: number } {
  const p = parseSnpId(snp.id);
  return { start: snp.pos, end: snp.pos + (p?.kind === 'del' ? p.length : 1) };
}

export type RowRefKind = 'sv' | 'snp' | 'diff' | 'graph';

/** What a row is selected as: an SV row cluster (kind sv), a SNP call (var-snp), a lift difference, a graph bubble. */
export function rowRefKind(row: FindRow): RowRefKind {
  if (svAliasOf(row)) return 'sv';
  if (row.seen_as.includes('snp')) return 'snp';
  if (row.seen_as.includes('diff')) return 'diff';
  return 'graph';
}

/** The per-read state a row's genotype is read as (the hub's provider_states.py kinds), or null when none applies. */
export function stateSpecOf(row: FindRow): Record<string, unknown> | null {
  if (row.kind === 'ins' || row.kind === 'del') {
    if (row.seen_as.includes('sv') || row.seen_as.includes('diff') || row.seen_as.includes('graph')) {
      return { kind: 'sv', t: row.kind === 'ins' ? 'I' : 'D', length: row.length };
    }
  }
  if (row.seen_as.includes('snp')) {
    const c = firstCell(row, 'snp');
    if (c) return snpStateSpec(c, snpAliasOf(row)?.id);
  }
  if (row.seen_as.includes('diff')) {
    const d = aliasOf(row, 'diff');
    const target = d?.target && typeof d.target === 'object' ? d.target
      : { target_id: d?.id ?? row.variantKey, revision: 1, target_type: 'geometry', chrom: row.chrom, ref_start: row.start, ref_end: row.end, alt_bp: Number(d?.alt_bp ?? 0) };
    return { kind: 'difference', target };
  }
  return null;
}

/** A SNP call's per-read state spec: its alleles and, for an insertion whose bases are known, the bases (Codex r3:
 *  +T and +G are two alleles, read by their bases). */
function snpStateSpec(c: Extract<FindCell, { carriers: number }>, snpId?: string | null): Record<string, unknown> {
  const inserted = snpIdInserted(snpId);
  return { kind: 'snp', alleles: c.alleles ?? [], alt: c.alt ?? undefined, variantKind: c.variant_kind ?? 'snv', length: c.length ?? 1,
    ...(inserted ? { inserted } : {}) };
}

/** A row's graph insertion as the graph carrier rule reads it (variant_states.prefetch_graph), if it has one. */
function graphStateSpec(row: FindRow): Record<string, unknown> | null {
  const a = row.aliases.find(x => x.source === 'graph' && x.registration_id && x.id);
  return a ? { kind: 'graph', carriers: { registration_id: a.registration_id, revisions: a.revisions ?? null, feature: a.id,
    ...(a.target ? { target: a.target } : {}) } } : null;
}

/**
 * One dataset's per-read state spec (Codex audit 63 D-7, m1 #1): read by the source that gave its displayed count
 * (cellView's order), with where it is read (`start`, `end`). A SNP call at its own anchor by the SNP reader (a 1 bp
 * insertion is never read by the SV engine's 10 bp floor), a native SV by its cluster (and a replacement's span), a
 * lift difference by its item, a graph insertion by the graph carrier rule; null when none applies.
 */
export function datasetStateSpec(row: FindRow, d: PoolDataset): (Record<string, unknown> & { start: number; end: number }) | null {
  const cells = row.cells[d.id] ?? {};
  const src = cellOrder(row, d.kind).find(x => cellHasCounts(cells[x]));
  const mine = (x: string) => row.aliases.find(a => a.source === x && a.dataset === d.id && a.id);
  if (src === 'snp') {
    const a = mine('snp'); const c = cells.snp;
    if (!a || !cellHasCounts(c)) return null;
    const id = String(a.id);
    const pos = typeof a.pos === 'number' ? a.pos : parseSnpId(id)?.pos ?? row.start;
    return { ...snpStateSpec(c, id), snpId: id, ...snpSpan(row, { pos, id }) };
  }
  if (src === 'sv') {
    const a = mine('sv') ?? row.aliases.find(x => x.source === 'sv' && x.dataset === d.id);
    // No cluster of its own: the rule Find counted it by (Codex audit 63 G3 #4: its count shown, its states read too).
    const counted = (cells.sv as { spec?: { t?: string; ref?: number; len?: number; ref_end?: number } } | undefined)?.spec;
    if (!a && counted && (counted.t === 'I' || counted.t === 'D') && typeof counted.ref === 'number' && typeof counted.len === 'number') {
      const refEnd = typeof counted.ref_end === 'number' ? counted.ref_end : null;
      return { kind: 'sv', t: counted.t, length: counted.len, ...(refEnd != null ? { ref_end: refEnd } : {}), start: counted.ref,
        end: refEnd ?? counted.ref + 1 };
    }
    if (!a || (a.t !== 'I' && a.t !== 'D')) return null;
    const ref = Number(a.ref), len = Number(a.len);
    const shaped = typeof a.ref_len === 'number' && typeof a.end === 'number';
    const refEnd = shaped ? Number(a.end) : a.t === 'D' ? (typeof a.end === 'number' ? Number(a.end) : ref + len) : null;
    return { kind: 'sv', t: a.t, length: len, ...(refEnd != null ? { ref_end: refEnd } : {}), start: ref, end: refEnd ?? ref + 1 };
  }
  if (src === 'diff') {
    const a = mine('diff');
    if (!a) return null;
    // The item Find counted, at its own target span (Codex audit 63 G3 #5: a matched item 5 bp along is read there,
    // never at the merged row's coordinates).
    const counted = (cells.diff as { spec?: { item_id?: string; pos?: number; end?: number } } | undefined)?.spec;
    const s0 = typeof counted?.pos === 'number' ? counted.pos : row.start;
    const e0 = typeof counted?.end === 'number' ? counted.end : row.end;
    const itemId = counted?.item_id != null ? String(counted.item_id) : String(a.id);
    const target = a.target && typeof a.target === 'object' ? a.target
      : { target_id: itemId, revision: 1, target_type: 'geometry', chrom: row.chrom, ref_start: s0, ref_end: e0, alt_bp: Number(a.alt_bp ?? 0) };
    return { kind: 'difference', target, item_id: itemId, ...(a.hap ? { hap: a.hap } : {}), start: s0, end: Math.max(e0, s0 + 1) };
  }
  if (src === 'graph') {
    const g = graphStateSpec(row);
    return g ? { ...g, start: row.start, end: Math.max(row.end, row.start + 1) } : null;
  }
  return null;
}

/** The datasets whose cells hold counts for a row: the ones its per-read states are asked of (never a "not scanned"). */
export function countedDatasets(row: FindRow, pool: PoolDataset[]): string[] {
  return pool.filter(d => Object.values(row.cells[d.id] ?? {}).some(c => cellHasCounts(c))).map(d => d.id);
}

/** A browser hub hit for a row (per-read states through provider_states.py), or null when it has none. */
export function rowHubHit(row: FindRow, pool: PoolDataset[], label = rowLabel(row)): HubSelected | null {
  const graph = graphStateSpec(row);
  // (a graph-only bubble is its graph carrier rule, not an SV of its length: Codex audit 63 D-7)
  const graphOnly = Boolean(graph) && row.seen_as.every(x => x === 'graph');
  const top = graphOnly ? graph : stateSpecOf(row) ?? graph;
  const counted = countedDatasets(row, pool);
  // A graph insertion keeps its carrier rule even past the count budget (no counted cell): every pooled dataset is asked
  // of it (Codex audit 63 D-7: the saved hit had no stateSpec at all).
  // ... and so does each dataset the budget ran out before (its graph cell 'not counted') when others were counted
  // (Codex audit 63 G3 #4: the fallback applied only when no dataset had counts).
  const pastBudget = graph ? pool.filter(d => d.kind !== 'other' && !counted.includes(d.id)
    && (row.cells[d.id]?.graph as { status?: string } | undefined)?.status === 'not_counted').map(d => d.id) : [];
  const datasets = counted.length ? [...counted, ...pastBudget] : graph ? pool.filter(d => d.kind !== 'other').map(d => d.id) : [];
  if (!top || !datasets.length) return null;
  // Each dataset by the source of its displayed count (D-7, m1 #1); the row's one spec stays for 3.2.1 sessions.
  const byDataset = Object.fromEntries(datasets.flatMap(id => {
    const d = pool.find(x => x.id === id);
    const own = d && counted.includes(id) ? datasetStateSpec(row, d) : null;
    return own ? [[id, own]] : graph && (!counted.length || pastBudget.includes(id))
      ? [[id, { ...graph, start: row.start, end: Math.max(row.end, row.start + 1) }]] : [];
  }));
  const spec = Object.keys(byDataset).length ? { ...top, byDataset } : top;
  const typeId = row.seen_as.includes('sv') ? 'var.sv' : row.seen_as.includes('snp') ? 'var.snp' : row.seen_as.includes('diff') ? 'var.diff' : 'graph.bubble';
  // (A SNP spec is read at the call's own position: the states engine takes the hit's start as the SNP's.)
  const snp = spec.kind === 'snp' ? snpAliasOf(row, pool) : null;
  const at = snp ? snpSpan(row, snp) : { start: row.start, end: row.end };
  return { setId: FIND_HUB_SET, hitId: row.variantKey, typeId, chrom: row.chrom, start: at.start, end: at.end, anchor: at.start,
    hasStates: true, stateSpec: spec, datasets, label } as HubSelected;
}

/** A row's pooled hit when its datasets are read by more than one rule (two or more per-dataset specs). */
function pooledHitOf(row: FindRow, pool: PoolDataset[], label: string): HubSelected | null {
  const hit = rowHubHit(row, pool, label);
  const by = (hit?.stateSpec as { byDataset?: Record<string, unknown> } | undefined)?.byDataset;
  return hit && by && Object.keys(by).length >= 2 ? hit : null;
}

/**
 * The ref a tick adds to the one selection. SV rows: the SV row's own feature (kind sv, per dataset: Genotype's SV
 * bar and the toolbar chip read it). SNP rows: the hub's var.snp hit of that scan (the same identity Hub › Sets
 * selects). Lift differences and graph bubbles: a Find hub hit (per-read states where they apply; else selected, not
 * combinable).
 */
export function rowRef(row: FindRow, pool: PoolDataset[]): VariantRef {
  const label = rowLabel(row);
  // The row's records (source, dataset, haplotype, id): a saved ref is resolved by them first (Codex r3 HIGH 1).
  const aliases = refAliasesOfRow(row);
  // The row's per-dataset rules go with an SV or SNP tick (Codex audit 63 G3 #3: one cluster's geometry or one call
  // was read in every pooled dataset).
  const pooledHit = pooledHitOf(row, pool, label);
  const sv = svAliasOf(row, pool);
  if (sv) return { ...svFeatureRef(sv, sv.datasetId, row.chrom), variantKey: row.variantKey, aliases, ...(pooledHit ? { pooledHit } : {}) };
  const snp = snpAliasOf(row, pool);
  if (snp) {
    const c = row.cells[snp.datasetId]?.snp;
    const spec = cellHasCounts(c) ? snpStateSpec(c, snp.id) : null;
    const setId = `browser:snp:${snp.datasetId}:${snp.scanKey}`;
    const hitId = `snp:${snp.datasetId}:${row.chrom}:${snp.id}`;
    const at = snpSpan(row, snp);
    const hubHit = { setId, hitId, typeId: 'var.snp', chrom: row.chrom, start: at.start, end: at.end, anchor: at.start, hasStates: Boolean(spec),
      ...(spec ? { stateSpec: spec } : {}), datasets: [snp.datasetId], label } as HubSelected;
    return { kind: 'var-snp' as FeatureRef['kind'], source: setId, id: hitId, chrom: row.chrom, start: at.start, end: at.end, label, colour: '#e11d48', hubHit,
      variantKey: row.variantKey, aliases, ...(pooledHit ? { pooledHit } : {}) };
  }
  const hit = rowHubHit(row, pool, label) ?? ({ setId: FIND_HUB_SET, hitId: row.variantKey, typeId: row.seen_as.includes('diff') ? 'var.diff' : 'graph.bubble',
    chrom: row.chrom, start: row.start, end: row.end, anchor: row.start, hasStates: false, datasets: pool.map(d => d.id), label } as HubSelected);
  // A difference ref is its first pooled dataset's difference (its own id and dataset, in the live-lift hub's set
  // browser:diff:<dataset>, as the hub selects it: two lifted datasets' differences of one id stay two refs), a graph
  // bubble its feature: never the pooled key alone (Codex r3 HIGH 1).
  const diff = row.seen_as.includes('diff');
  const own = diff ? diffAliasOf(row, pool) : row.aliases.find(a => a.source === 'graph' && a.id);
  const source = diff && own?.dataset ? `browser:diff:${own.dataset}` : FIND_HUB_SET;
  return { kind: (diff ? 'var-diff' : 'graph-bubble') as FeatureRef['kind'], source, id: own?.id ? String(own.id) : row.variantKey,
    ...(diff && own?.dataset ? { datasetId: String(own.dataset) } : {}),
    chrom: row.chrom, start: row.start, end: row.end, label, colour: diff ? '#0f766e' : '#57534e', hubHit: hit, variantKey: row.variantKey, aliases };
}

/** A row's lift difference of its first pooled dataset (its alias), if any. */
function diffAliasOf(row: FindRow, pool: PoolDataset[]) {
  const diffs = row.aliases.filter(a => a.source === 'diff' && a.dataset && a.id);
  return [...diffs].sort((a, b) => pool.findIndex(d => d.id === a.dataset) - pool.findIndex(d => d.id === b.dataset))[0];
}

/** Kinds of the one selection that are variants (the footer lists these). */
export const VARIANT_REF_KINDS = ['sv', 'var-snp', 'var-diff', 'graph-bubble'];

/**
 * Whether a selected ref is this row (Codex r3 HIGH 1): the row it resolves to among `rows` (the listed rows; default:
 * this one alone) by variantRefIdentity.ts's one order: its own records (an SV cluster also by the SV row's jitter rule),
 * then its key, then an older key that fits exactly one of `rows`.
 */
export function refIsRow(f: FeatureRef & { variantKey?: string }, row: FindRow, pool: PoolDataset[],
  sameSv: (f: FeatureRef, sv: SvLike, ds: string, chrom: string) => boolean, rows: readonly FindRow[] = [row]): boolean {
  void pool;
  const list = rows.includes(row) ? rows : [...rows, row];
  return resolveRefRow(f, list, (ref, a) => Boolean(a.dataset) && (a.t === 'I' || a.t === 'D')
    && sameSv(ref, { t: a.t as 'I' | 'D', ref: Number(a.ref), len: Number(a.len) }, String(a.dataset), row.chrom)) === row;
}

// ── Δ / q ───────────────────────────────────────────────────────────────────

/** Rows as Δ / q features (the first FIND_DELTA_Q_MAX_FEATURES with per-read states). */
export function deltaQFeatures(rows: FindRow[], pool: PoolDataset[], max = FIND_DELTA_Q_MAX_FEATURES): FindFeature[] {
  const out: FindFeature[] = [];
  for (const row of rows) {
    if (out.length >= max) break;
    const hit = withoutGraphRule(rowHubHit(row, pool));
    // (Δ compares datasets: a variant counted in one dataset only has nothing to compare.)
    if (!hit || hit.datasets!.length < 2) continue;
    const label = hit.label ?? row.variantKey;
    out.push({ key: row.variantKey, label, kind: hit.typeId, chrom: row.chrom, start: row.start, end: row.end,
      refs: [{ kind: (hit.typeId === 'var.sv' ? 'sv' : hit.typeId.replace(/[._]/g, '-')) as FeatureRef['kind'], source: FIND_HUB_SET, id: row.variantKey,
        chrom: row.chrom, start: row.start, end: row.end, label, hubHit: hit }] });
  }
  return out;
}

/** A hit without the datasets it reads by the graph carrier rule (Find's Δ / q reads reads, and its route does not
 *  read graph paths: never silent no-states, Codex audit 63 G3 #6); null when that is all of it. */
function withoutGraphRule(hit: HubSelected | null): HubSelected | null {
  const spec = (hit?.stateSpec ?? {}) as Record<string, unknown>;
  if (!hit) return null;
  const by = spec.byDataset as Record<string, { kind?: unknown } | null> | undefined;
  // (each dataset by its own displayed rule first: a top-level graph spec with native rules per dataset still has
  // usable comparisons, Codex audit 63 G4 #15)
  if (!by) return spec.kind === 'graph' ? null : hit;
  const keep = (hit.datasets ?? []).filter(id => (by[id]?.kind ?? spec.kind) !== 'graph');
  if (!keep.length) return null;
  if (keep.length === (hit.datasets ?? []).length) return hit;
  return { ...hit, datasets: keep, stateSpec: { ...spec, byDataset: Object.fromEntries(Object.entries(by).filter(([id]) => keep.includes(id))) } } as HubSelected;
}

export const GRAPH_RULE_DQ_REASON = 'Read by the graph carrier rule: compare its datasets in Compare (Find\'s Δ / q reads reads, not graph paths)';

/** The row's datasets read by the graph carrier rule (no Δ / q cell of their own; G4 #15). */
export function graphRuledDatasets(row: FindRow, pool: PoolDataset[]): Set<string> {
  const hit = rowHubHit(row, pool);
  if (!hit) return new Set();
  const kept = new Set(withoutGraphRule(hit)?.datasets ?? []);
  return new Set((hit.datasets ?? []).filter(id => !kept.has(id)));
}

/** Why a row has no Δ / q (its cell's title). */
export function noDeltaQReason(row: FindRow, pool: PoolDataset[]): string {
  if (!stateSpecOf(row) && !graphStateSpec(row)) return 'No per-read genotype for a graph-only bubble in Find (Genotype reads its paths)';
  if (countedDatasets(row, pool).length < 2) return 'Counted in one dataset only: nothing to compare';
  const hit = rowHubHit(row, pool);
  if (hit && (withoutGraphRule(hit)?.datasets?.length ?? 0) < 2) return GRAPH_RULE_DQ_REASON;
  return `Past the first ${FIND_DELTA_Q_MAX_FEATURES} variants: zoom in`;
}

/** The Find run's identity for findDeltaQ's cache: the view and the rows listed. */
export function findRunId(response: FindResponse | null): string | null {
  if (!response) return null;
  const r = response.region;
  return `variants-find|${r.chrom}:${r.start}-${r.end}`;
}

/** Re-exported for the table. */
export type { FindResponse, FindRow };
