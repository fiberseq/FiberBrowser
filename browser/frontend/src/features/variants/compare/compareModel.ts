/**
 * Variants › Compare (3.2.1, V6): what is compared and how.
 *
 * `variants.compare` (V6 owns its shape, CONTRACT §1):
 *   { subject?: 'graph' | 'variant',            // which body shows (graph: the docked graph Quantify card)
 *     graph?: GraphQuantOpen,                    // V2's migration hand-off of a saved floating card (opened once)
 *     aliases?: CompareAlias[],                  // the Find row's per-dataset aliases of the compared variant
 *     settings?: VariantQuantSettings,           // native SV / lift difference: part, comparison, measures, options
 *     spec?: QuantSpec }                         // its table's display and statistics
 *
 * Graph insertions keep the graph card's own state (`graphQuant`, saved with the session, read by Python's
 * get_graph_quant); `graphQuant.open` is the one source of truth for the graph body.
 *
 * A native SV or a lift difference is quantified by `POST /api/variants/quantify` (services/variant_quant.py): the
 * same units-source shape as `/api/graph/quantify`, so the same body draws it and the Python twin computes the same
 * table (quantify_variant).
 */
import { fetchApiText, type ReadRequestOptions } from '../../../api/sharedFetch';
import { useBrowserStore } from '../../../stores/browserStore';
import { datasetPanelView } from '../../../utils/panelScope';
import { sameChrom } from '../../../utils/chromAliases';
import type { FeatureRef } from '../../../stores/featureStore';
import { DEFAULT_QUANT_SPEC, normalizeQuantSpec, type QuantSpec } from '../../windowQuant/spec';
import { DEFAULT_GRAPH_QUANT_SETTINGS, GRAPH_AXES, GRAPH_MEASURES, normalizeGraphQuantSettings, type GraphQuantOpen } from '../../graphPanel/carriers/store';
import type { GraphFeatureRef } from '../../graphPanel/carriers/api';
import type { CarrierQuantResponse } from '../../graphPanel/carriers/GraphQuantCard';
import { featureLabel } from '../../graphPanel/carriers/actions';
import { findLoadedDifference } from '../../liveLift/differenceCache';
import { svClusterOfFeature } from '../svFeatures';
import type { PoolDataset } from '../findModel';
import { hiddenReadsByDataset } from '../../hub/selectionParity';
import { strandsByDataset } from '../scanTarget';
import { qualityFiltersCanDropReads } from '../workspaceSettingsKey';
import type { EvidencePolicy, VariantRef } from '../variantsState';

export const VARIANT_PARTS = ['interior', 'site', 'junction', 'flanks'] as const;
export const DELETION_PARTS = ['junction', 'flanks'] as const;
export const VARIANT_COMPARISONS = ['carriers-datasets', 'carriers', 'genotype-datasets', 'datasets'] as const;
export type VariantComparison = typeof VARIANT_COMPARISONS[number];

/** The server's refusal for graph deletions and replacements (services/variant_quant.GRAPH_REFUSAL). */
export const GRAPH_REFUSAL = 'carriers vs non-carriers on graph bounds: insertions only in this release';
export const DELETION_NOTE = 'A deletion has no inserted sequence: Compare measures its junction (the shared sequence next to each breakpoint) or its flanks.';

export interface VariantQuantSettings {
  part: string;
  comparison: VariantComparison;
  measures: string[];
  axis: typeof GRAPH_AXES[number];
  flank: number; junction: number; margin: number; opening_bp: number;
  interior_bins: number; flank_bins: number; size_from: number; size_to: number;
  /** The insertion lens's caps per dataset (an even sample above them; the notes say so). */
  max_carriers: number; max_reference: number;
}

// services/variant_quant.DEFAULTS (the graph card's tunables, plus the lens caps): held together by test_variants_compare.py.
export const DEFAULT_VARIANT_QUANT_SETTINGS: VariantQuantSettings = Object.freeze({
  part: 'interior', comparison: 'carriers-datasets', measures: [...DEFAULT_GRAPH_QUANT_SETTINGS.measures], axis: 'scaled',
  flank: 500, junction: 150, margin: 50, opening_bp: 150, interior_bins: 20, flank_bins: 10, size_from: 0, size_to: 90,
  max_carriers: 500, max_reference: 500,
}) as VariantQuantSettings;

const CAP = (v: unknown, d: number, lo: number, hi: number) => (typeof v === 'number' && Number.isFinite(v) ? Math.round(Math.min(hi, Math.max(lo, v))) : d);

export function normalizeVariantQuantSettings(raw: unknown): VariantQuantSettings {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const g = normalizeGraphQuantSettings({ ...r, part: 'interior', comparison: 'carriers-datasets' });
  const d = DEFAULT_VARIANT_QUANT_SETTINGS;
  return {
    part: typeof r.part === 'string' && (VARIANT_PARTS as readonly string[]).includes(r.part) ? r.part : d.part,
    comparison: typeof r.comparison === 'string' && (VARIANT_COMPARISONS as readonly string[]).includes(r.comparison) ? r.comparison as VariantComparison : d.comparison,
    measures: g.measures.filter(m => (GRAPH_MEASURES as readonly string[]).includes(m)), axis: g.axis,
    flank: g.flank, junction: g.junction, margin: g.margin, opening_bp: g.opening_bp, interior_bins: g.interior_bins, flank_bins: g.flank_bins,
    size_from: g.size_from, size_to: g.size_to,
    max_carriers: CAP(r.max_carriers, d.max_carriers, 1, 5000), max_reference: CAP(r.max_reference, d.max_reference, 0, 5000),
  };
}

export interface CompareAlias { dataset: string; sv?: { t: 'I' | 'D'; ref: number; len: number; end?: number; ref_len?: number; alt_len?: number };
  target?: Record<string, unknown> }

export interface CompareState {
  subject?: 'graph' | 'variant';
  graph?: GraphQuantOpen;
  aliases?: CompareAlias[];
  /** The variant the aliases are of (compareAliasIdentity of the focus Compare › was given): aliases are used only
   * while the focus is that variant (Codex r2 HIGH 5). */
  aliasesFor?: string;
  settings?: VariantQuantSettings;
  spec?: QuantSpec;
  /** The variant whose comparison was closed (×): Compare shows nothing until another is picked. */
  dismissed?: string;
}

export function compareState(raw: unknown): CompareState {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  return {
    ...(r.subject === 'graph' || r.subject === 'variant' ? { subject: r.subject } : {}),
    ...(r.graph && typeof r.graph === 'object' ? { graph: r.graph as GraphQuantOpen } : {}),
    ...(typeof r.dismissed === 'string' ? { dismissed: r.dismissed } : {}),
    ...(Array.isArray(r.aliases) ? { aliases: r.aliases.filter((a): a is CompareAlias => Boolean(a) && typeof (a as CompareAlias).dataset === 'string') } : {}),
    ...(typeof r.aliasesFor === 'string' ? { aliasesFor: r.aliasesFor } : {}),
    settings: normalizeVariantQuantSettings(r.settings),
    spec: r.spec ? normalizeQuantSpec(r.spec) : { ...DEFAULT_QUANT_SPEC, measures: [] },
  };
}

/** The identity Compare's saved aliases are bound to: the focus's kind, source, dataset, chromosome and id. */
export function compareAliasIdentity(focus: Pick<FeatureRef, 'kind' | 'id' | 'chrom' | 'datasetId' | 'source'> | undefined | null): string {
  // (An SV ref's id is "T:ref:len": its chromosome and dataset make it one variant.)
  return focus ? JSON.stringify([focus.kind, focus.source ?? null, focus.datasetId ?? null, focus.chrom ?? null, focus.id]) : '';
}

/**
 * The saved per-dataset aliases that apply to this focus: only those saved for it (Compare › of its Find row). A focus
 * changed any other way (Inspect, a hub link, Python's set_variants_tab, the footer) or aliases saved without their
 * variant (an older session) give none, so each dataset is asked about the focus itself.
 */
export function compareAliases(state: CompareState, focus: Pick<FeatureRef, 'kind' | 'id' | 'chrom' | 'datasetId' | 'source'> | undefined | null): CompareAlias[] {
  if (!focus || !state.aliases?.length || !state.aliasesFor) return [];
  return state.aliasesFor === compareAliasIdentity(focus) ? state.aliases : [];
}

/** The Find row's aliases a comparison takes per dataset: native SV clusters and lift differences. */
export function aliasesOfRow(row: { chrom: string; start: number; end: number; variantKey: string;
  aliases: Array<Record<string, unknown> & { source: string; dataset?: string | null }> }): CompareAlias[] {
  const out: CompareAlias[] = [];
  for (const a of row.aliases) {
    const ds = typeof a.dataset === 'string' ? a.dataset : null;
    if (!ds || out.some(o => o.dataset === ds)) continue;
    if (a.source === 'sv' && (a.t === 'I' || a.t === 'D') && Number.isFinite(Number(a.ref)) && Number.isFinite(Number(a.len))) {
      out.push({ dataset: ds, sv: { t: a.t, ref: Number(a.ref), len: Number(a.len),
        ...(typeof a.end === 'number' ? { end: a.end } : {}), ...(typeof a.ref_len === 'number' ? { ref_len: a.ref_len } : {}),
        ...(typeof a.alt_len === 'number' ? { alt_len: a.alt_len } : {}) } });
    } else if (a.source === 'diff') {
      const target = a.target && typeof a.target === 'object' ? a.target as Record<string, unknown>
        : { target_id: String(a.id ?? row.variantKey), revision: 1, target_type: 'geometry', chrom: row.chrom, ref_start: row.start, ref_end: row.end,
          alt_bp: Number(a.alt_bp ?? 0) };
      out.push({ dataset: ds, target });
    }
  }
  return out;
}

// ── The subject ─────────────────────────────────────────────────────────────

export type CompareSubject =
  | { kind: 'graph-open' }
  | { kind: 'graph-insertion'; ref: GraphFeatureRef; label: string }
  | { kind: 'graph-refused'; label: string }
  | { kind: 'variant'; request: VariantQuantRef; label: string; deletion: boolean }
  | { kind: 'snp'; label: string }
  | { kind: 'unresolved'; label: string; why: string }
  | { kind: 'none' };

export interface VariantQuantRef {
  kind: 'sv' | 'difference'; chrom: string; dataset_id?: string; id: string; label?: string;
  sv?: { t: 'I' | 'D'; ref: number; len: number; end?: number; ref_len?: number; alt_len?: number };
  target?: Record<string, unknown>;
}

/** A graph bubble ref (the graph selection's, the hub's): its registration, revisions and target binding. */
export function graphFeatureOfRef(f: FeatureRef): GraphFeatureRef | null {
  const m = /^browser:graph:([^:]+):(\{.*\}):([^:]+)$/.exec(String(f.source ?? ''));
  if (!m && f.chrom && Number.isFinite(f.start)) {
    // A Find row's graph insertion: its graph alias (registration, revisions, target binding) or its hit's carrier rule
    // (Codex audit 63 D-7: the Find ref named no graph package, so Compare could not open it).
    const alias = ((f as { aliases?: Array<Record<string, unknown>> }).aliases ?? []).find(a => a.source === 'graph' && a.registration_id);
    const carriers = (f.hubHit as { stateSpec?: { carriers?: Record<string, unknown> } } | undefined)?.stateSpec?.carriers;
    const g = alias ? { registration_id: alias.registration_id, revisions: alias.revisions, target: alias.target, feature: alias.id } : carriers;
    if (g?.registration_id && g.revisions && typeof g.revisions === 'object') {
      // (with its feature id: the graph checks it is the same insertion, not the one now at this place, G3 #8)
      const id = g.feature != null && g.feature !== '' ? String(g.feature) : undefined;
      return { registrationId: String(g.registration_id), revisions: g.revisions as GraphFeatureRef['revisions'], target: String(g.target ?? ''),
        contig: f.chrom, position: f.start!, ...(id ? { id } : {}) };
    }
  }
  if (!m || !f.chrom || !Number.isFinite(f.start)) return null;
  let revisions: GraphFeatureRef['revisions'];
  try { revisions = JSON.parse(m[2]); } catch { return null; }
  return { registrationId: m[1], revisions, target: m[3], contig: f.chrom, position: f.start! };
}

function differenceTarget(f: FeatureRef, datasetId: string | undefined): Record<string, unknown> | null {
  const spec = (f.hubHit as { stateSpec?: { target?: Record<string, unknown> } } | undefined)?.stateSpec;
  if (spec?.target && typeof spec.target === 'object') return spec.target;
  if (!datasetId || !f.chrom) return null;
  const s = useBrowserStore.getState();
  const liftKey = s.datasets.find(d => d.id === datasetId)?.live_lift?.key ?? '';
  const d = findLoadedDifference(datasetId, liftKey, f.chrom, { id: f.id, hap: '', pos: f.start ?? 0, kind: 'insertion' }) as
    { id: string; t_start: number; t_end: number; alt_bp: number; target?: Record<string, unknown> } | null;
  if (!d) return null;
  return d.target ?? { target_id: d.id, revision: 1, target_type: 'geometry', chrom: f.chrom, ref_start: d.t_start, ref_end: d.t_end, alt_bp: d.alt_bp };
}

/** What Compare shows: the open graph card, a graph insertion to open, a refused graph bubble, a native SV / lift
 * difference, or why not. */
export function compareSubject(state: CompareState, focus: VariantRef | undefined, graphOpen: boolean, aliases: CompareAlias[] = []): CompareSubject {
  if (graphOpen && state.subject !== 'variant') return { kind: 'graph-open' };
  if (!focus || state.dismissed === focus.id) return graphOpen ? { kind: 'graph-open' } : { kind: 'none' };
  const label = focus.label || focus.id;
  const kind = focus.kind as string;
  if (kind === 'graph-bubble') {
    if (focus.end != null && focus.start != null && focus.end > focus.start) return { kind: 'graph-refused', label };
    const ref = graphFeatureOfRef(focus);
    if (ref) return { kind: 'graph-insertion', ref, label };
    const sv = aliases.find(a => a.sv);
    if (sv?.sv) return variantSubject({ kind: 'sv', chrom: focus.chrom ?? '', dataset_id: sv.dataset, id: `${sv.sv.t}:${sv.sv.ref}:${sv.sv.len}`, label, sv: sv.sv }, label);
    return { kind: 'unresolved', label, why: 'Quantify this insertion from the graph (right-click it › Quantify this insertion…): its graph package is not named here.' };
  }
  if (kind === 'var-snp') {
    // A Find row seen as a SNP call and as a lift difference / SV / graph insertion: Compare takes the source it can
    // compare, the row's key kept (Codex audit 63 M1 #18); a SNP call alone is refused.
    const diff = aliases.find(a => a.target);
    if (diff?.target && focus.chrom) return variantSubject({ kind: 'difference', chrom: focus.chrom, dataset_id: diff.dataset, id: focus.id, label, target: diff.target }, label);
    const sv = aliases.find(a => a.sv);
    if (sv?.sv && focus.chrom) return variantSubject({ kind: 'sv', chrom: focus.chrom, dataset_id: sv.dataset, id: `${sv.sv.t}:${sv.sv.ref}:${sv.sv.len}`, label, sv: sv.sv }, label);
    const g = graphFeatureOfRef(focus);
    if (g && (focus as { aliases?: unknown[] }).aliases) return { kind: 'graph-insertion', ref: g, label };
    return { kind: 'snp', label };
  }
  if (kind === 'sv') {
    const c = svClusterOfFeature(focus);
    if (!c || !focus.datasetId || !focus.chrom) return { kind: 'unresolved', label, why: 'This SV has no dataset or position here.' };
    const shaped = c.ref_len != null && c.alt_len != null;
    const sv = { t: c.t, ref: c.ref, len: c.len, ...(c.t === 'D' || shaped ? { end: c.end } : {}), ...(shaped ? { ref_len: c.ref_len, alt_len: c.alt_len } : {}) };
    return variantSubject({ kind: 'sv', chrom: focus.chrom, dataset_id: focus.datasetId, id: focus.id, label, sv }, label);
  }
  if (kind === 'var-diff') {
    const src = String(focus.source ?? '');
    const ds = focus.datasetId ?? (src.startsWith('browser:diff:') ? src.slice('browser:diff:'.length) : undefined)
      ?? aliases.find(a => a.target)?.dataset;
    const target = aliases.find(a => a.target && a.dataset === ds)?.target ?? differenceTarget(focus, ds);
    if (!target || !ds || !focus.chrom) return { kind: 'unresolved', label, why: 'Open this difference from Find (Compare ›) or the Differences row first: its geometry is not loaded here.' };
    return variantSubject({ kind: 'difference', chrom: focus.chrom, dataset_id: ds, id: focus.id, label, target }, label);
  }
  return { kind: 'unresolved', label, why: 'Compare takes SVs, lift differences and graph insertions.' };
}

function variantSubject(request: VariantQuantRef, label: string): CompareSubject {
  const deletion = request.sv ? request.sv.t === 'D'
    : Number(request.target?.alt_bp ?? 0) < Number(request.target?.ref_end ?? 0) - Number(request.target?.ref_start ?? 0) || Number(request.target?.alt_bp ?? 0) <= 0;
  return { kind: 'variant', request, label, deletion };
}

/** The part a subject is measured on (a deletion has no interior: its junction). */
export function effectivePart(settings: VariantQuantSettings, deletion: boolean): string {
  return deletion && !(DELETION_PARTS as readonly string[]).includes(settings.part) ? 'junction' : settings.part;
}

// ── The request ─────────────────────────────────────────────────────────────

export interface VariantQuantRequest {
  ref: VariantQuantRef;
  datasets: Array<{ dataset_id: string; sv?: CompareAlias['sv']; target?: Record<string, unknown> }>;
  comparison: VariantComparison;
  options: Record<string, unknown>;
  measures: string[];
  policy: EvidencePolicy;
  genotype?: Record<string, unknown>;
  /** Each compared dataset's displayed reads (its panel's subset; [] an empty one), whatever the comparison (G3 #13). */
  read_ids?: Record<string, string[]>;
  /** With Spanning reads only: each compared dataset's displayed panel view, the window its reads must span before
   *  carriers are classified or the lens samples (merge audit 63 Codex 321 r2 #7). */
  views?: Record<string, [number, number]>;
}

/** Each dataset's displayed view on ``chrom`` (its panel's), when Spanning reads only or a read-dropping workspace
 *  quality filter is active; null otherwise (a pan then changes no comparison). The comparison's body and key carry
 *  it (merge audit 63 Codex 321 r2 #7; 3.2.1 Variants filter parity). */
export function compareViews(s: ReturnType<typeof useBrowserStore.getState>, ids: string[], chrom: string): Record<string, [number, number]> | null {
  if (!s.spanningOnly && !qualityFiltersCanDropReads(s)) return null;
  const out: Record<string, [number, number]> = {};
  for (const id of ids) {
    const v = datasetPanelView(s, id);
    if (sameChrom(v.chrom, chrom)) out[id] = [Math.floor(v.start), Math.ceil(v.end)];
  }
  return out;
}

/** The pool's datasets for this comparison: each with its own alias of the variant (the Find row's), else the ref's. */
export function compareDatasets(ref: VariantQuantRef, pool: PoolDataset[], aliases: CompareAlias[]): VariantQuantRequest['datasets'] {
  const out: VariantQuantRequest['datasets'] = [];
  const ids = [...new Set([...(ref.dataset_id ? [ref.dataset_id] : []), ...pool.filter(d => d.kind !== 'other').map(d => d.id)])];
  for (const id of ids) {
    const a = aliases.find(x => x.dataset === id);
    const lifted = pool.find(d => d.id === id)?.kind === 'lifted' || (ref.kind === 'difference' && ref.dataset_id === id);
    if (lifted) {
      const target = a?.target ?? (ref.kind === 'difference' && ref.dataset_id === id ? ref.target : undefined);
      out.push(target ? { dataset_id: id, target } : { dataset_id: id });
    } else {
      out.push(a?.sv ? { dataset_id: id, sv: a.sv } : { dataset_id: id });
    }
  }
  return out;
}

export function variantQuantBody(q: VariantQuantRequest): Record<string, unknown> {
  // The exact body, its key too (Codex audit 63 D-19): the SV conflict rules, DAF strands, and the reads hidden with
  // Hide read in the compared datasets' panels (never measured while hidden).
  const s = useBrowserStore.getState();
  const ids = new Set(q.datasets.map(d => d.dataset_id));
  const hidden = Object.fromEntries(Object.entries(hiddenReadsByDataset(s)).filter(([ds, v]) => ids.has(ds) && v.length).map(([ds, v]) => [ds, [...v].sort()]));
  const strands = strandsByDataset(s, [...ids]);
  return { ref: q.ref, datasets: q.datasets, comparison: q.comparison, options: q.options, measures: q.measures, policy: q.policy,
    ...(q.genotype ? { genotype: q.genotype } : {}),
    ...(q.read_ids ? { read_ids: q.read_ids } : {}),
    ...(q.views ? { views: q.views } : {}),
    ...(Object.keys(strands).length ? { strands } : {}),
    conflict_options: s.svConflictOptions, ...(Object.keys(hidden).length ? { hidden_reads: hidden } : {}) };
}

export class VariantQuantError extends Error {
  constructor(public status: number, public code: string, message: string) { super(message); }
}

export async function fetchVariantQuant(q: VariantQuantRequest, signal?: AbortSignal): Promise<CarrierQuantResponse> {
  const { signalFilterUrl } = await import('../../../utils/signalFilters');
  const { readPolicyUrl } = await import('../../../utils/readPolicyParams');
  // On the subject's panel's own reference (as Find's and Genotype's requests; Codex audit 63 G3 #14).
  const { variantGenome } = await import('../genotypeActions');
  const genome = variantGenome(q.ref.dataset_id);
  const url = genome ? `/api/variants/quantify?panel_genome=${encodeURIComponent(genome)}` : '/api/variants/quantify';
  // (Through the shared API transport, 3.1.5: listed by the activity tracker, and counted as foreground work, so another
  // window's settings are not adopted, and this request aborted, while it runs; Codex 321 merge-up #4.)
  // (The body read inside the count too; a read-only POST: the loaded reads stay, READ_SAFE_ANALYSIS_POSTS.)
  const { response, text } = await fetchApiText(signalFilterUrl(readPolicyUrl(url)), { method: 'POST', credentials: 'include', signal,
    activity: { label: 'Computing variants…' },
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(variantQuantBody(q)) } as ReadRequestOptions);
  let out: any = null;
  try { out = text ? JSON.parse(text) : null; } catch { out = null; }
  if (!response.ok) throw new VariantQuantError(response.status, out?.code ?? `http_${response.status}`, out?.detail ?? (text.slice(0, 200) || response.statusText));
  return out as CarrierQuantResponse;
}

/** The graph card's open state for a graph insertion ref (the host panel: a graph-mode panel of its registration). */
export function graphOpenFor(ref: GraphFeatureRef, label?: string): GraphQuantOpen {
  const s = useBrowserStore.getState();
  const host = s.panels.find(p => p.viewMode === 'graph' && (p as { graphView?: { registrationId?: string } }).graphView?.registrationId === ref.registrationId)
    ?? s.panels.find(p => p.viewMode === 'graph');
  return { panelId: host?.id ?? '', ref, label: label ?? featureLabel(ref) };
}

export { DEFAULT_QUANT_SPEC };
