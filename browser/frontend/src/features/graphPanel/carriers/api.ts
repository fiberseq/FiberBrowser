/**
 * Carriers and Quantify on graph bounds (3.2 graph-panel interactions): /api/graph/features, /api/graph/carriers and
 * /api/graph/quantify (routers/graph_panel.py, services/graph_panel/carriers.py). The server resolves the insertion
 * on every path, judges every read and gives per-read units and carrier groups; the card computes the table with the
 * window-quant engine (engine.ts computeQuant), as the Python twin does from the same units.
 */
import { fetchApiText, type ReadRequestOptions } from '../../../api/sharedFetch';
import { signalFilterUrl } from '../../../utils/signalFilters';
import { readPolicyUrl } from '../../../utils/readPolicyParams';
import { useBrowserStore, type BrowserState } from '../../../stores/browserStore';
import { hiddenReadsByDataset } from '../../../utils/hiddenReads';
import { cohortReadIds } from '../../variants/scanTarget';
import type { MeasureDef } from '../../windowQuant/measures';
import type { QuantGroupDef } from '../../windowQuant/engine';
import type { GraphRevisions } from '../types';

/** An insertion of a registered graph: its boundary on the target (the target base after the slot). */
export interface GraphFeatureRef {
  registrationId: string;
  revisions: GraphRevisions;
  target: string;
  contig: string;
  position: number;
  /** The server's id (ins:<target>:<lo>-<hi>:<node digest>) once resolved. */
  id?: string;
  /** Allele length (bp) as the graph draws it, for labels before the server answers. */
  bp?: number;
}

export type CarrierStatus = 'carrier' | 'non-carrier' | 'not covering';

export interface CarrierRead { dataset: string; id: string; aid: string; path: string; hap: string | null; status: CarrierStatus; evidence: string | null }

export interface CarrierObservation {
  dataset: string; label: string; kind: 'graph' | 'linear'; binding: string; contig: string; hap: string | null;
  path_status: string; reason?: string; counts: Record<CarrierStatus, number>;
  bound?: { bound: number[][]; flanks: number[][]; view: number[]; words: string; kind: string; bp: number };
}

export interface GraphFeatureInfo {
  id: string; kind: 'insertion'; target: string; contig: string; lo: number; hi: number; position: number; bp: number;
  carrier_paths: string[]; non_carrier_paths: string[]; zygosity: 'heterozygous' | 'homozygous' | 'none';
  paths: Record<string, { status: string; interior?: number[]; junction?: number; reason?: string; bp?: number }>;
}

export interface CarriersResponse {
  feature: GraphFeatureInfo; options: Record<string, unknown>; observations: CarrierObservation[]; reads: CarrierRead[];
  counts: Record<CarrierStatus, number>; notes: string[];
}

export interface GraphProfile {
  axis: 'scaled' | 'bp'; allele_bp: number; flank: number;
  bins: Array<{ seg: 'left' | 'interior' | 'right'; a: number; b: number }>;
  series: Array<{ measure: string; group: string; values: Array<number | null>; bp: number[] }>;
}

export interface GraphQuantResponse {
  feature: GraphFeatureInfo; options: Record<string, unknown>; comparison: string;
  measures: Array<Omit<MeasureDef, 'available'>>;
  data: Record<string, { units: Record<string, number[]>; readSource?: string }>;
  groups: QuantGroupDef[]; assignments: Record<string, Record<string, number>>; boundsBp: number;
  observations: CarrierObservation[]; counts: Record<CarrierStatus, number>; notes: string[]; header: string[];
  profile: GraphProfile;
  /** Carriers with no non-carriers: no comparison, so no test of equal shares (the card and the twin both). */
  noComparison?: boolean;
  /** dataset -> analysis id -> read name (units are keyed by analysis id). */
  read_names?: Record<string, Record<string, string>>;
}

export class GraphCarrierError extends Error {
  constructor(public status: number, public code: string, message: string) { super(message); }
}

async function post<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  // The read rules graph reads use (duplicate / QC-fail toggles, uncalled reads, signal filters): the same rows.
  // (Through the shared API transport, 3.1.5: listed by the activity tracker, and counted as foreground work, so another
  // window's settings are not adopted, and this request aborted, while it runs; Codex 321 merge-up #4.)
  // (The body read inside the count too; a read-only POST: the loaded reads stay, READ_SAFE_ANALYSIS_POSTS.)
  const { response, text } = await fetchApiText(signalFilterUrl(readPolicyUrl(url)), { method: 'POST', credentials: 'include', signal,
    activity: { label: 'Analysing…' },
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } as ReadRequestOptions);
  let out: any = null;
  try { out = text ? JSON.parse(text) : null; } catch { out = null; }
  if (!response.ok) {
    const e = out?.error ?? {};
    throw new GraphCarrierError(response.status, e.code ?? `http_${response.status}`, e.message ?? (text.slice(0, 200) || response.statusText));
  }
  return out as T;
}

export const featureField = (ref: GraphFeatureRef) => ref.id ?? { target: ref.target, position: ref.position };

/** `cohort`: the displayed reads (graphCohort; G5 #8), or only the hidden reads (`'hidden'`: a carrier action that
 *  replaces a panel's subset reads every shown read, never a hidden one). */
export function fetchCarriers(ref: GraphFeatureRef, options: Record<string, unknown>, datasets?: string[], signal?: AbortSignal,
  cohort: 'displayed' | 'hidden' = 'displayed'): Promise<CarriersResponse> {
  const c = graphCohort(ref.contig);
  return post('/api/graph/carriers', { registration_id: ref.registrationId, revisions: ref.revisions, feature: featureField(ref), options,
    ...(datasets ? { datasets } : {}), ...(cohort === 'displayed' ? c : c.hidden_reads ? { hidden_reads: c.hidden_reads } : {}) }, signal);
}

export function fetchGraphQuant(ref: GraphFeatureRef, q: { options: Record<string, unknown>; measures: string[]; comparison: string; datasets?: string[] },
  signal?: AbortSignal): Promise<GraphQuantResponse> {
  return post('/api/graph/quantify', { registration_id: ref.registrationId, revisions: ref.revisions, feature: featureField(ref),
    options: q.options, measures: q.measures, comparison: q.comparison, ...(q.datasets ? { datasets: q.datasets } : {}),
    ...graphCohort(ref.contig) }, signal);
}

/**
 * The displayed reads a graph quantification reads (Codex audit 63 G4 #4): each dataset's panel subset (Keep only,
 * cluster focus; [] an empty one) and its reads hidden with Hide read. Part of the request body, so of every key made
 * from it (GraphQuantCard keys on it too). On any chromosome, as the Variants paths (displayedReadIds, G7 #5): a Keep
 * only is a read set, whatever contig its panel shows (`_contig`: the feature's, kept for the callers' keys).
 */
export function graphCohort(_contig: string | null | undefined, s: BrowserState = useBrowserStore.getState()): { read_ids?: Record<string, string[]>; hidden_reads?: Record<string, string[]> } {
  const ids = [...new Set(s.panels.filter(p => p.contentType === 'dataset' && p.datasetId).map(p => p.datasetId!))];
  const readIds = cohortReadIds(s, ids);
  const hidden = Object.fromEntries(Object.entries(hiddenReadsByDataset(s)).filter(([, v]) => v.length).map(([ds, v]) => [ds, [...v].sort()]));
  return { ...(Object.keys(readIds).length ? { read_ids: readIds } : {}), ...(Object.keys(hidden).length ? { hidden_reads: hidden } : {}) };
}

export function fetchGraphFeatures(q: { registrationId: string; revisions: GraphRevisions; target: string; start: number; end: number; minBp?: number },
  signal?: AbortSignal): Promise<{ features: GraphFeatureInfo[] }> {
  return post('/api/graph/features', { registration_id: q.registrationId, revisions: q.revisions, target: q.target, start: q.start, end: q.end,
    min_bp: q.minBp ?? 0 }, signal);
}
