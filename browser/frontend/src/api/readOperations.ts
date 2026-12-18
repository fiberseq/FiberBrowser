import { prefetchReadRegion, prepareReadNavigation } from './readPrefetch';
export { cancelReadPrefetch, setReadPrefetchMargin } from './readPrefetch';
import { signalFilterParams } from '../utils/signalFilters';
import { readPolicyParams } from '../utils/readPolicyParams';
import { canProjectReadRegion, lookupReadRegion, rememberReadRegion, readRegionGeneration, lookupExactReadResponse, rememberExactReadResponse, completeExactReadSvSummary } from './loadedReadRegion';
import type { ReadsResponse, SvSummary } from '../components/tracks/read-track/types';
import { READ_STREAM_TYPE } from './readStream';
import type { ReadRequestOptions } from './sharedFetch';
import { readBinaryBytes, READ_BINARY_TYPE } from './readBinary';

/** The routes a read panel loads its reads from (loading feedback: hooks/useActivityMirrors.ts). */
export const READ_TRACK_ROUTES = ['/api/reads/compact', '/api/reads/compact_all', '/api/linked/reads/compact'];
import type { ClusterMetricCohort, FireResponse, FilterMode, MetaResponse } from '../types';
import { fetchJson, fetchJsonSharedGet, withSortedParams } from './sharedFetch';
import type { QualityGatePayload } from '../utils/ruleMatching';

/** A feature_hub term: the hub hits whose per-read state is counted, and the state that counts. */
export interface FeatureHubPayload {
  hits: Array<{ set_id: string; hit_id: string; chrom: string; start: number; end: number }>;
  state: '1' | '0';
}

const API_BASE = '/api';

export async function getMeta(chrom: string, start: number, end: number, datasetId?: string): Promise<MetaResponse> {
  const params = new URLSearchParams({ chrom, start: start.toString(), end: end.toString() });
  if (datasetId) params.set('dataset_id', datasetId);
  // Dense reads follow the duplicate / QC-fail toggles (as the read track).
  return fetchJson(`${API_BASE}/meta?${readPolicyParams(params)}`);
}

export async function getMetaAll(chrom: string, start: number, end: number): Promise<{ profiles: Record<string, { nucleosome_profile: number[]; subnuc_profile: number[] }> }> {
  const params = new URLSearchParams({ chrom, start: start.toString(), end: end.toString() });
  return fetchJson(`${API_BASE}/meta_all?${readPolicyParams(params)}`);
}

export function compactReadsQueryKey(params: URLSearchParams): string {
  return withSortedParams(`${API_BASE}/reads/compact`, signalFilterParams(params));
}

export function compactReadsAllQueryKey(params: URLSearchParams): string {
  return withSortedParams(`${API_BASE}/reads/compact_all`, signalFilterParams(params));
}

export function linkedCompactReadsQueryKey(params: URLSearchParams): string {
  return withSortedParams(`${API_BASE}/linked/reads/compact`, readPolicyParams(params));
}

function readTransportOptions(params: URLSearchParams, options?: ReadRequestOptions): ReadRequestOptions | undefined {
  // Small display samples cost less to parse as JSON. Dense cohorts benefit
  // from keeping their evidence in columns until rows are actually accessed.
  const count = params.get('max_reads');
  if (params.get('full_working_set') !== 'true' && count !== '0' && Number(count || 0) < 2000) return options;
  const headers = new Headers(options?.headers);
  headers.set('Accept', READ_BINARY_TYPE);
  return { ...options, headers };
}

export async function getCompactReads<T = any>(params: URLSearchParams, options?: ReadRequestOptions): Promise<T> {
  if (options?.signal?.aborted) throw new DOMException('Request aborted', 'AbortError');
  params = signalFilterParams(params);
  prepareReadNavigation(params);
  const key = compactReadsQueryKey(params);
  const cached = lookupExactReadResponse<ReadsResponse>(key) ?? lookupReadRegion(params);
  if (cached) {
    prefetchReadRegion(params, readRegionGeneration(), cached);
    return cached as T;
  }
  const generation = readRegionGeneration();
  const transport = readTransportOptions(params, options);
  const limit = Number(params.get('max_reads') || 0);
  const streaming = canProjectReadRegion(params) && (limit === 0 || limit >= 2000);
  const headers = new Headers(transport?.headers);
  if (streaming) headers.set('Accept', READ_STREAM_TYPE);
  const data = await fetchJsonSharedGet<T>(key, { ...transport, headers,
    onReadProgress: streaming ? options?.onReadProgress : undefined });
  const bytes = data && typeof data === 'object' ? readBinaryBytes.get(data) : undefined;
  if (bytes !== undefined && canProjectReadRegion(params)) rememberReadRegion(params, data as ReadsResponse, bytes, generation);
  if (!lookupReadRegion(params)) rememberExactReadResponse(key, data, generation);
  if (!options?.signal?.aborted) prefetchReadRegion(params, generation, data as ReadsResponse);
  return data;
}

/** The SV summary a large named load left out (`sv_summary_deferred`; services/read_endpoint.py defer_sv_summary):
 * the same request's reads (kept on the server), only their summary. */
export async function getDeferredSvSummary(params: URLSearchParams, key: string | null, signal?: AbortSignal):
    Promise<{ summary: SvSummary | null; stale: boolean }> {
  const only = new URLSearchParams(params);
  only.delete('defer_sv_summary');
  only.set('sv_summary_only', 'true');
  // The load's summary key: the server answers sv_summary_stale if these reads or their filters changed since.
  if (key) only.set('sv_summary_key', key);
  const data = await fetchJson<{ sv_summary?: SvSummary; sv_summary_stale?: boolean }>(
    withSortedParams(`${API_BASE}/reads/compact`, signalFilterParams(only)), { signal });
  if (data?.sv_summary_stale) return { summary: null, stale: true };
  const summary = data?.sv_summary ?? null;
  // The load's own response, kept for an exact revisit, carries its summary from now on (no second follow-up).
  if (!signal?.aborted) completeExactReadSvSummary(compactReadsQueryKey(signalFilterParams(params)), key, summary);
  return { summary, stale: false };
}

/** Whether a compact_all response is a first paint: some dataset has only its drawn reads (services/first_paint.py). */
export function isPartialReadsAll(data: unknown): boolean {
  const datasets = (data as { datasets?: Record<string, ReadsResponse> } | null)?.datasets;
  return Object.values(datasets ?? {}).some(entry => Boolean(entry?.first_paint?.partial));
}

/** The request for a first paint's full set: the same view, built on the server's background pool. */
export function fullSetParams(params: URLSearchParams): URLSearchParams {
  const full = new URLSearchParams(params);
  full.delete('first_paint');
  full.set('background', 'true');
  return full;
}

/** The view's own request, without the transport flags (first_paint, background). */
function plainReadsParams(params: URLSearchParams): URLSearchParams {
  const plain = new URLSearchParams(params);
  plain.delete('first_paint');
  plain.delete('background');
  return plain;
}

export async function getCompactReadsAll<T = any>(params: URLSearchParams, options?: ReadRequestOptions): Promise<T> {
  if (options?.signal?.aborted) throw new DOMException('Request aborted', 'AbortError');
  const plain = plainReadsParams(params);
  const ids = (params.get('dataset_ids') || params.get('dataset_id') || '').split(',');
  for (const id of ids) {
    const request = signalFilterParams(new URLSearchParams(plain));
    request.delete('dataset_ids');
    request.set('dataset_id', id);
    request.set('prefetch_batch', 'true');
    prepareReadNavigation(request);
  }
  const generation = readRegionGeneration();
  const key = compactReadsAllQueryKey(params);
  const cached = lookupExactReadResponse<T>(key);
  const data = cached ?? await fetchJsonSharedGet<T>(key, readTransportOptions(params, options));
  // A first paint is never remembered: the same request must reach the server again for the full set.
  const partial = isPartialReadsAll(data);
  if (!cached && !partial) {
    rememberExactReadResponse(key, data, generation);
    if (params.get('background') === 'true') {
      // The full set also answers this view's first-paint request (a revisit draws it at once).
      const firstPaint = new URLSearchParams(plain);
      firstPaint.set('first_paint', 'true');
      rememberExactReadResponse(compactReadsAllQueryKey(firstPaint), data, generation);
    }
  }
  if (!options?.signal?.aborted && !partial) {
    const datasets = (data as { datasets?: Record<string, ReadsResponse> })?.datasets;
    for (const [id, reads] of Object.entries(datasets ?? {})) {
      const request = signalFilterParams(new URLSearchParams(plain));
      request.delete('dataset_ids');
      request.set('dataset_id', id);
      request.set('prefetch_batch', 'true');
      prefetchReadRegion(request, generation, reads);
    }
  }
  return data;
}

export async function getLinkedCompactReads<T = any>(params: URLSearchParams, options?: ReadRequestOptions): Promise<T> {
  return fetchJsonSharedGet<T>(linkedCompactReadsQueryKey(params), options);
}

export async function getFire(chrom: string, start: number, end: number): Promise<FireResponse> {
  const params = new URLSearchParams({ chrom, start: start.toString(), end: end.toString() });
  return fetchJson(`${API_BASE}/fire?${params}`);
}

export async function filterReads(
  chrom: string,
  start: number,
  end: number,
  peakRegions: Array<{ start: number; end: number }>,
  filterMode: FilterMode,
  spanning: boolean,
  datasetId: string,
  layer?: string | null,
  sampleSeed?: string,
): Promise<{ read_ids: string[] }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString(),
    dataset_id: datasetId
  });
  return fetchJson(`${API_BASE}/filter?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      peak_regions: peakRegions,
      filter_mode: filterMode,
      ...(layer && { layer }),
      sample_seed: sampleSeed ?? null,
    }),
  });
}

export interface AnalysisFilterResult {
  read_ids: string[];
  total: number;
  filtered: number;
}

export async function filterReadsByAnalysisRule(
  chrom: string,
  start: number,
  end: number,
  spanning: boolean,
  datasetIds: string[],
  opts: {
    /** 'value': the molecule metric itself (missing values never pass). */
    metric: string;
    /** 'between': threshold <= value <= thresholdMax. */
    operator: string;
    threshold: number;
    thresholdMax?: number | null;
    /** A molecule_metric term's metric id ('nuc.nrl', ...). */
    moleculeMetric?: string;
    /** A feature_hub term (metric 'count': the hits where the read is in `state`). */
    featureHub?: FeatureHubPayload;
    rule?: { size_min: number; size_max: number | null; conditions: any[]; quality_gates?: QualityGatePayload[] };
    peakRegions?: number[][];
    scopeWindows?: number[][];
    layer?: string | null;
    transcriptionState?: string | null;
    geneIds?: string[];
    sampleSeed?: string;
    /** A panel on another assembly: its reference's key (genes and chromosomes are that reference's). */
    panelGenome?: string | null;
  },
): Promise<{ results: Record<string, AnalysisFilterResult> }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString(),
  });
  if (opts.panelGenome) params.set('panel_genome', opts.panelGenome);
  return fetchJson(`${API_BASE}/filter_by_analysis_rule?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_ids: datasetIds,
      metric: opts.metric,
      operator: opts.operator,
      threshold: opts.threshold,
      ...(opts.thresholdMax != null && { threshold_max: opts.thresholdMax }),
      ...(opts.moleculeMetric && { molecule_metric: opts.moleculeMetric }),
      ...(opts.featureHub && { feature_hub: opts.featureHub }),
      ...(opts.rule && { rule: opts.rule }),
      ...(opts.peakRegions && { peak_regions: opts.peakRegions }),
      ...(opts.scopeWindows && { scope_windows: opts.scopeWindows }),
      ...(opts.layer && { layer: opts.layer }),
      ...(opts.transcriptionState && { transcription_state: opts.transcriptionState }),
      ...(opts.geneIds && { gene_ids: opts.geneIds }),
      sample_seed: opts.sampleSeed ?? null,
    }),
  });
}

export interface SortReadsResult {
  no_op_reason?: string;
  cluster_order: number[];
  read_sort_order: string[];
  /** Per cluster: the metric's sum and the reads with a value, so several requests pool into one cluster order. */
  cluster_stats?: Record<string, { sum: number; n: number }>;
}

export async function sortReads(
  chrom: string,
  start: number,
  end: number,
  spanning: boolean,
  datasetIds: string[],
  sortBy: string,
  opts?: {
    rule?: { size_min: number; size_max: number | null; conditions: any[]; quality_gates?: QualityGatePayload[] };
    /** sortBy 'value': the molecule metric (missing values sort last). */
    moleculeMetric?: string;
    /** sortBy 'feature_hub': the count of the hits where the read is in the state. */
    featureHub?: FeatureHubPayload;
    descending?: boolean;
    linked?: boolean;
    peakRegions?: number[][];
    selectedPeakWindows?: number[][];
    layer?: string | null;
    transcriptionState?: string | null;
    geneIds?: string[];
    sampleSeed?: string;
    readIds?: Record<string, string[]>;
    /** Reads hidden in each panel (Hide read), by dataset: never sorted (every analysis uses the displayed reads). */
    excludeReadIds?: Record<string, string[]>;
    clusterAssignments?: Record<string, Record<string, number>>;
    /** sortBy 'projection': the Projection tab's map features (its peaks, rules, threshold). */
    projection?: {
      peakRegions: Array<{ start: number; end: number; mode?: string }>;
      clusterFeatureRules?: unknown[];
      subnucleosomalThreshold?: number;
      /** The whole clustering the map is drawn from (the sort may order a subset of it). */
      clusterAssignments?: Record<string, Record<string, number>>;
      /** The fit's molecule metric cohort (as the Projection tab sends it); empty: none sent. */
      metricCohort?: ClusterMetricCohort;
      /** The reads the map is laid out from, by request id (a refilled panel: the fit's members); the rest are placed
       * on that map. Absent: every read of clusterAssignments (3.1.4). */
      mapReadIds?: Record<string, string[]>;
    };
    /** A panel on another assembly: its reference's key (genes and chromosomes are that reference's). */
    panelGenome?: string | null;
    /** Live lift: a split panel's haplotype by dataset (absent: every haplotype of the dataset). */
    liftHapByDataset?: Record<string, string>;
    signal?: AbortSignal;
    /** A cache warm-up (the first sort after a refill pass): the server computes it in the background, yielding to
     * every other request, and keeps only its caches (the answer has no results). */
    warm?: boolean;
  }
): Promise<{ results: Record<string, SortReadsResult>; error?: string }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  if (opts?.panelGenome) params.set('panel_genome', opts.panelGenome);
  if (opts?.warm) params.set('warm', 'true');
  return fetchJson(`${API_BASE}/sort_reads?${params}`, {
    signal: opts?.signal,
    // A warm-up runs in the background (nobody waits for it): not listed in the loading feedback.
    ...(opts?.warm ? { activity: { quiet: true, background: true } } : {}),
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_ids: datasetIds,
      sort_by: sortBy,
      ...(opts?.rule && { rule: opts.rule }),
      ...(opts?.moleculeMetric && { molecule_metric: opts.moleculeMetric }),
      ...(opts?.featureHub && { feature_hub: opts.featureHub }),
      descending: opts?.descending ?? true,
      ...(opts?.linked !== undefined && { linked: opts.linked }),
      ...(opts?.peakRegions && { peak_regions: opts.peakRegions }),
      ...(opts?.selectedPeakWindows && { selected_peak_windows: opts.selectedPeakWindows }),
      ...(opts?.layer && { layer: opts.layer }),
      ...(opts?.transcriptionState && { transcription_state: opts.transcriptionState }),
      ...(opts?.geneIds && { gene_ids: opts.geneIds }),
      ...(opts?.readIds && { read_ids: opts.readIds }),
      ...(opts?.excludeReadIds && { exclude_read_ids: opts.excludeReadIds }),
      ...(opts?.clusterAssignments && { cluster_assignments: opts.clusterAssignments }),
      ...(opts?.liftHapByDataset && { lift_hap_by_dataset: opts.liftHapByDataset }),
      ...(opts?.projection && {
        projection: {
          peak_regions: opts.projection.peakRegions,
          cluster_feature_rules: opts.projection.clusterFeatureRules ?? [],
          subnucleosomal_threshold: opts.projection.subnucleosomalThreshold ?? 90,
          ...(opts.projection.clusterAssignments && { cluster_assignments: opts.projection.clusterAssignments }),
          ...(opts.projection.metricCohort && Object.keys(opts.projection.metricCohort).length
            && { cluster_metric_cohort: opts.projection.metricCohort }),
          ...(opts.projection.mapReadIds && Object.keys(opts.projection.mapReadIds).length
            && { map_read_ids: opts.projection.mapReadIds }),
        },
      }),
      sample_seed: opts?.sampleSeed ?? null,
    }),
  });
}

export interface AutozoomResult {
  success: boolean;
  chrom?: string;
  start?: number;
  end?: number;
  spanning_reads?: number;
  original_start?: number;
  original_end?: number;
  message?: string;
  best_count?: number;
  left_primer?: number;
  right_primer?: number;
  primer_clip?: number;
}

export async function autozoom(
  chrom: string,
  start: number,
  end: number,
  spanning: boolean,
  datasetIds: string[],
  distance: number = 1000,
  minReads: number = 5,
  primerClip: number = 50,
  clusterWindow: number = 100
): Promise<AutozoomResult> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  return fetchJson(`${API_BASE}/autozoom?${readPolicyParams(params)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_ids: datasetIds,
      distance,
      min_reads: minReads,
      primer_clip: primerClip,
      cluster_window: clusterWindow
    }),
  });
}

export interface CompactRead {
  id: string;
  intervals: Array<[number, number, number]>;
  methyl?: Array<[number, number, string, number]>;
}

export interface ClusterExpandResult {
  reads: CompactRead[];
  count: number;
  cluster_counts: Record<number, number>;
  total_in_clusters: number;
}

export async function clusterExpand(
  chrom: string,
  start: number,
  end: number,
  clusterIds: number[],
  datasetId: string,
  maxReads: number = 500
): Promise<ClusterExpandResult> {
  const params = new URLSearchParams({ chrom, start: start.toString(), end: end.toString() });
  return fetchJson(`${API_BASE}/cluster_expand?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      cluster_ids: clusterIds,
      dataset_id: datasetId,
      max_reads: maxReads,
    }),
  });
}

export interface WorkingSetInfo {
  has_working_set: boolean;
  working_count: number;
  total_spanning: number;
  total_overlapping: number;
  has_clusters: boolean;
  cluster_count: number;
  cluster_sizes: Record<number, number>;
  max_working_reads: number;
  sample_seed?: string;
}

export async function getWorkingSetInfo(
  chrom: string,
  start: number,
  end: number,
  datasetId: string,
  sampleSeed?: string,
): Promise<WorkingSetInfo> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    dataset_id: datasetId,
  });
  if (sampleSeed) params.set('sample_seed', sampleSeed);
  return fetchJson(`${API_BASE}/working_set_info?${params}`);
}
