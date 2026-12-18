import type { ClusterFeatureRule, ClusterMetricCohort, ClusterResponse, FilterMode, PeakMode } from '../types';
import { fetchJson } from './sharedFetch';
import { useReadActionsStore } from '../stores/readActionsStore';

const API_BASE = '/api';

export async function clusterReads(
  chrom: string,
  start: number,
  end: number,
  peakIndices: number[],
  k: number,
  filterMode: FilterMode,
  spanning: boolean,
  datasetId: string
): Promise<ClusterResponse> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString(),
    dataset_id: datasetId
  });
  return fetchJson(`${API_BASE}/cluster?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ peak_indices: peakIndices, k, filter_mode: filterMode }),
  });
}

export interface PeakRegionWithMode {
  start: number;
  end: number;
  mode?: PeakMode;  // 'accessibility' (default) or 'tf'
}

/** The reads hidden with Hide read in the panels a clustering run covers, per dataset (undefined: none). */
export function excludedReadIdsFor(keys: string[]): Record<string, string[]> | undefined {
  const hidden = useReadActionsStore.getState().excludedReadIds;
  const entries = keys.map(k => [k, [...(hidden[k] ?? [])].sort()] as const).filter(([, ids]) => ids.length > 0);
  return entries.length ? Object.fromEntries(entries) : undefined;
}

export async function clusterAllReads(
  chrom: string,
  start: number,
  end: number,
  peakRegions: Array<PeakRegionWithMode>,
  k: number,
  spanning: boolean,
  datasetIds: string[],
  method: string = 'kmeans',
  readIds?: Record<string, string[]>,
  maxReads?: number,
  subnucleosomalThreshold: number = 90,
  accessibilityThreshold: number = 0.5,
  extraChroms?: string[],
  sampleSeed?: string,
  clusterFeatureRules?: ClusterFeatureRule[],
  viewports?: Array<{dataset_id:string;result_key:string;chrom:string;start:number;end:number;read_ids?:string[];lift_hap?:string;strand?:'CT'|'GA';peak_regions?:Array<{start:number;end:number;mode?:string}>}>,
  /**
   * method 'graph': community resolution (higher gives more, smaller clusters).
   * panelGenome: the run's reference when it is a panel's own (another
   * assembly): reads, chromosomes and gene-conditioned rules come from it.
   */
  options?: { resolution?: number; panelGenome?: string | null; preparationSampleCount?: number | null; signal?: AbortSignal;
    /** The fit's label space (the datasets' fit id on the server, so renders share orders as the browser does). */
    labelSpace?: string;
    /** Number the fit after this reference (utils/referenceFitMatch.ts); the answer's matched_label_space says so. */
    reference?: import('../utils/referenceFitMatch').ClusterReferencePayload | null },
): Promise<{
  /** The reference's label space when the fit took its numbers (options.reference). */
  matched_label_space?: string;
  label_map?: Record<number, number>;
  results: Record<string, ClusterResponse>;
  joint_cohort?: { policy: string; shared_molecules: number; removed_rows: number; rows: number };
  cluster_patterns?: Record<number, number[]>;
  cluster_centroids?: Record<number, number[]>;
  cluster_peak_widths?: number[];
  /** The fit's molecule metric cohort (only when a cluster rule has a molecule metric term): sent back with the
   * patterns or centroids for dynamic assignment. */
  cluster_metric_cohort?: ClusterMetricCohort;
  /** The feature thresholds the model was fitted with (with its patterns or centroids). */
  subnucleosomal_threshold?: number;
  accessibility_threshold?: number;
  peak_regions?: Array<{ start: number; end: number; mode?: string }>;
  sample_seed?: string | null;
  cluster_random_state?: number;
  timings?: Record<string, number>;
}> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  if (options?.panelGenome) params.set('panel_genome', options.panelGenome);
  const body: Record<string, unknown> = {
    peak_regions: peakRegions,
    k,
    method,
    dataset_ids: datasetIds,
    subnucleosomal_threshold: subnucleosomalThreshold,
    accessibility_threshold: accessibilityThreshold
  };
  if (viewports?.length) body.viewports = viewports;
  if (options?.preparationSampleCount) body.preparation_sample_count = options.preparationSampleCount;
  if (options?.labelSpace) body.label_space = options.labelSpace;
  if (options?.reference) body.reference = options.reference;
  if (method === 'graph' && options?.resolution != null) body.resolution = options.resolution;
  if (readIds) {
    body.read_ids = readIds;
  }
  // Reads the user hid in a panel (Hide read) are never clustered: each window's own panel (by its result key), else
  // each dataset's main panel.
  const excluded = viewports?.length ? excludedReadIdsFor(viewports.map(v => v.result_key)) : excludedReadIdsFor(datasetIds);
  if (excluded) body[viewports?.length ? 'exclude_read_ids_by_view' : 'exclude_read_ids'] = excluded;
  if (maxReads) {
    body.max_reads = maxReads;
  }
  if (sampleSeed) {
    body.sample_seed = sampleSeed;
  }
  if (extraChroms && extraChroms.length > 0) {
    body.extra_chroms = extraChroms;
  }
  if (clusterFeatureRules && clusterFeatureRules.length > 0) {
    body.cluster_feature_rules = clusterFeatureRules;
  }
  return fetchJson(`${API_BASE}/cluster_all?${params}`, {
    signal: options?.signal,
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** One dataset panel of a comparison view; its result comes back under result_key. */
export interface MatchedViewPanel {
  lift_hap?: string;
  dataset_id: string;
  result_key: string;
  read_ids?: string[];
  /** Reads hidden in the panel (Hide read): never clustered. */
  exclude_read_ids?: string[];
  strand?: 'CT' | 'GA';
}

/** One side of a two-view (haplotype) comparison. */
export interface MatchedClusterView {
  id: string;
  chrom: string;
  start: number;
  end: number;
  panels: MatchedViewPanel[];
  /** Absolute features in genomic order; feature i of each view is matched. */
  peak_regions: PeakRegionWithMode[];
  /** Match this view's features right to left, each read in reverse (an inverted locus). */
  reverse?: boolean;
}

export interface MatchedClusterPanelResult {
  assignments: Record<string, number>;
  cluster_counts: Record<number, number>;
  view_id: string;
  dataset_id: string;
  eligible_read_count: number;
  peak_covering_read_count: number;
  analysis_read_count: number;
}

export interface MatchedClusterResponse {
  results: Record<string, MatchedClusterPanelResult>;
  mode: 'joint' | 'separate';
  method: string;
  /** shared: a state means the same in both views; per_view: each view has its own states; per_view_matched: each
   * view has its own states, numbered after the first view's nearest state (separate mode's default). */
  label_space: 'shared' | 'per_view' | 'per_view_matched';
  feature_count: number;
  bins_per_feature: number;
  cluster_patterns?: Record<number, number[]> | null;
  balanced_fit_reads: number;
  total_reads: number;
  view_separation_nmi: number | null;
  dataset_separation_nmi: number | null;
  sample_seed?: string;
  timings?: Record<string, number>;
}

/** Cluster two comparison views on matched features (POST /api/cluster_matched_views). */
export async function clusterMatchedViews(args: {
  views: MatchedClusterView[];
  mode: 'joint' | 'separate';
  k: number;
  method: string;
  binsPerFeature?: number;
  balanceViews?: boolean;
  /** Separate mode: number each view's states after the first view's nearest state (default true). */
  matchLabels?: boolean;
  maxReads?: number;
  sampleSeed?: string;
  subnucleosomalThreshold?: number;
  accessibilityThreshold?: number;
}, init?: { signal?: AbortSignal }): Promise<MatchedClusterResponse> {
  const body: Record<string, unknown> = {
    views: args.views,
    mode: args.mode,
    k: args.k,
    method: args.method,
    bins_per_feature: args.binsPerFeature ?? 20,
    balance_views: args.balanceViews ?? true,
    match_labels: args.matchLabels ?? true,
    subnucleosomal_threshold: args.subnucleosomalThreshold ?? 90,
    accessibility_threshold: args.accessibilityThreshold ?? 0.5,
  };
  if (args.maxReads) body.max_reads = args.maxReads;
  if (args.sampleSeed) body.sample_seed = args.sampleSeed;
  return fetchJson(`${API_BASE}/cluster_matched_views`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    ...(init?.signal ? { signal: init.signal } : {}),
  });
}

/** The fit's molecule metric cohort as a request field, only when there is one (as assignToClusters sends it). */
function metricCohortField(cohort?: ClusterMetricCohort): { cluster_metric_cohort?: ClusterMetricCohort } {
  return cohort && Object.keys(cohort).length ? { cluster_metric_cohort: cohort } : {};
}

export async function dissolveCluster(
  chrom: string,
  start: number,
  end: number,
  clusterToDissolve: number,
  currentAssignments: Record<string, Record<string, number>>,
  peakRegions: Array<PeakRegionWithMode>,
  datasetIds: string[],
  spanning: boolean,
  subnucleosomalThreshold: number = 90,
  accessibilityThreshold: number = 0.5,
  sampleSeed?: string,
  clusterFeatureRules?: ClusterFeatureRule[],
  /** A panel on another assembly: its reference's key (panel_genome). */
  panelGenome?: string | null,
  options?: {
    // The fit's molecule metric cohort (the store's clusterMetricCohort): metric columns rank these reads against
    // the fitted reads. Absent or empty: the server's stored cohort (no explicit peaks), else these reads' own.
    metricCohort?: ClusterMetricCohort;
  },
): Promise<{ results: Record<string, ClusterResponse> }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  if (panelGenome) params.set('panel_genome', panelGenome);
  return fetchJson(`${API_BASE}/dissolve_cluster?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      cluster_to_dissolve: clusterToDissolve,
      current_assignments: currentAssignments,
      peak_regions: peakRegions,
      dataset_ids: datasetIds,
      subnucleosomal_threshold: subnucleosomalThreshold,
      accessibility_threshold: accessibilityThreshold,
      sample_seed: sampleSeed ?? null,
      cluster_feature_rules: clusterFeatureRules ?? [],
      ...metricCohortField(options?.metricCohort),
    }),
  });
}

export interface DissolvedCluster {
  cluster: number;
  count: number;
  reason: string;
  merged_into?: Record<number, number>;
  dominant_target?: number | null;
  /** "Merge by" strategy that judged it alike, and its score (absent for small clusters on older servers). */
  strategy?: string;
  score?: number;
}

/** "Merge by" for Merge similar clusters (utils/mergeStrategies.ts); absent: cosine at maxCosineSimilarity. */
export interface MergeByOptions {
  strategy?: string;
  /** The strategy's threshold (cosine: the similarity cutoff). */
  threshold?: number;
}

export async function autoCullClusters(
  chrom: string,
  start: number,
  end: number,
  currentAssignments: Record<string, Record<string, number>>,
  peakRegions: Array<PeakRegionWithMode>,
  datasetIds: string[],
  spanning: boolean,
  subnucleosomalThreshold: number = 90,
  accessibilityThreshold: number = 0.5,
  minFraction: number = 0.05,
  maxCosineSimilarity: number = 0.95,
  sampleSeed?: string,
  clusterFeatureRules?: ClusterFeatureRule[],
  /** A panel on another assembly: its reference's key (panel_genome). */
  panelGenome?: string | null,
  mergeBy?: MergeByOptions,
  options?: {
    /** The fit's molecule metric cohort, as for dissolveCluster. */
    metricCohort?: ClusterMetricCohort;
  },
): Promise<{ results: Record<string, ClusterResponse>; dissolved: DissolvedCluster[]; merge?: Record<string, unknown> }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  if (panelGenome) params.set('panel_genome', panelGenome);
  return fetchJson(`${API_BASE}/auto_cull_clusters?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      current_assignments: currentAssignments,
      peak_regions: peakRegions,
      dataset_ids: datasetIds,
      subnucleosomal_threshold: subnucleosomalThreshold,
      accessibility_threshold: accessibilityThreshold,
      min_fraction: minFraction,
      max_cosine_similarity: maxCosineSimilarity,
      ...(mergeBy?.strategy ? { merge_strategy: mergeBy.strategy } : {}),
      ...(mergeBy?.threshold != null ? { merge_threshold: mergeBy.threshold } : {}),
      sample_seed: sampleSeed ?? null,
      cluster_feature_rules: clusterFeatureRules ?? [],
      ...metricCohortField(options?.metricCohort),
    }),
  });
}

export type ProjectionMethod = 'pca' | 'umap' | 'tsne';

export interface ProjectionResponse {
  coords_x: number[];
  coords_y: number[];
  read_ids: string[];
  dataset_ids: string[];
  labels_before: number[];
  labels_after: number[] | null;
  cluster_centroids_before: Record<string, [number, number]>;
  cluster_centroids_after: Record<string, [number, number]> | null;
  dissolved: DissolvedCluster[];
  method: string;
  variance_explained: number[] | null;
  feature_dim: number;
  n_reads: number;
  sample_seed?: string;
  projection_random_state?: number;
  /** Datasets clustered at other peaks than the first one, left out of this projection. */
  skipped_datasets?: string[];
  /** Per read: DAF strand (CT/GA, '' unknown) and alignment orientation (+/-). */
  strands?: string[];
  alignment_strands?: string[];
  /** t-SNE: false for reads placed by their nearest embedded reads (over the cap). */
  embedded?: boolean[] | null;
  /** What defines the map: method, seed, perplexity, neighbours, feature digest, cap. */
  projection_params?: ProjectionParams | null;
}

export interface ProjectionParams {
  method: string;
  random_state: number;
  sample_seed?: string;
  n_reads: number;
  feature_dim: number;
  perplexity?: number;
  n_neighbors?: number;
  feature_digest?: string;
  max_reads?: number;
  n_embedded?: number;
  seconds?: number;
  cache_hit?: boolean;
  [key: string]: unknown;
}

export async function fetchClusterProjection(
  chrom: string,
  start: number,
  end: number,
  datasetIds: string[],
  peakRegions: Array<PeakRegionWithMode>,
  method: ProjectionMethod,
  spanning: boolean,
  options: {
    simulateAutocull?: boolean;
    minFraction?: number;
    maxCosineSimilarity?: number;
    /** "Merge by" for the merge preview (same as Merge similar clusters). */
    mergeStrategy?: string;
    mergeThreshold?: number;
    subnucleosomalThreshold?: number;
    accessibilityThreshold?: number;
    nComponents?: number;
    sampleSeed?: string;
    clusterFeatureRules?: ClusterFeatureRule[];
    signal?: AbortSignal;
    // Active cluster-tree branch assignments (datasetId -> readId -> cluster).
    // Sent so the backend uses the branch shown in the UI, not its stored map.
    clusterAssignments?: Record<string, Record<string, number>>;
    /** Per-read DAF strand (CT/GA): loads deamination marks, so only for the export. */
    includeStrands?: boolean;
    /** The fit's molecule metric cohort, as for dissolveCluster. */
    metricCohort?: ClusterMetricCohort;
    /** A panel on another assembly: its reference's key (panel_genome). */
    panelGenome?: string | null;
    /** Build the map from another cluster mode at the same peaks (absent: the clustering's modes). */
    featureMode?: string | null;
  } = {}
): Promise<ProjectionResponse> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString(),
  });
  if (options.panelGenome) params.set('panel_genome', options.panelGenome);
  return fetchJson(`${API_BASE}/cluster_projection?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_ids: datasetIds,
      peak_regions: peakRegions,
      method,
      n_components: options.nComponents ?? 2,
      simulate_autocull: options.simulateAutocull ?? false,
      min_fraction: options.minFraction ?? 0.05,
      max_cosine_similarity: options.maxCosineSimilarity ?? 0.95,
      ...(options.mergeStrategy ? { merge_strategy: options.mergeStrategy } : {}),
      ...(options.mergeThreshold != null ? { merge_threshold: options.mergeThreshold } : {}),
      subnucleosomal_threshold: options.subnucleosomalThreshold ?? 90,
      accessibility_threshold: options.accessibilityThreshold ?? 0.5,
      sample_seed: options.sampleSeed ?? null,
      cluster_feature_rules: options.clusterFeatureRules ?? [],
      ...(options.clusterAssignments ? { cluster_assignments: options.clusterAssignments } : {}),
      ...(options.includeStrands ? { include_strands: true } : {}),
      ...(options.featureMode ? { feature_mode: options.featureMode } : {}),
      ...metricCohortField(options.metricCohort),
    }),
    signal: options.signal,
  });
}

/** One clustered molecule's map colours (from /api/cluster_molecules). */
export interface ClusterMoleculeSummary {
  span: number;
  m6a: number | null;
  m6a_per_kb: number | null;
  frac: Record<string, number>;
  /** With a position: the layer covering it ('linker': no call; null: the read doesn't cover it). */
  state?: string | null;
}
export interface ClusterMoleculesResponse {
  molecules: Record<string, Record<string, ClusterMoleculeSummary>>;
  layers: string[];
  position: number | null;
}

/** Each clustered molecule's summary for the map's colours, from the clustered reads (not the read panels). */
export async function fetchClusterMolecules(
  chrom: string, start: number, end: number, datasetIds: string[], spanning: boolean,
  options: {
    clusterAssignments?: Record<string, Record<string, number>>;
    sampleSeed?: string;
    position?: number | null;
    panelGenome?: string | null;
    signal?: AbortSignal;
  } = {},
): Promise<ClusterMoleculesResponse> {
  const params = new URLSearchParams({ chrom, start: String(start), end: String(end), spanning: String(spanning) });
  if (options.panelGenome) params.set('panel_genome', options.panelGenome);
  return fetchJson(`${API_BASE}/cluster_molecules?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_ids: datasetIds,
      sample_seed: options.sampleSeed ?? null,
      ...(options.clusterAssignments ? { cluster_assignments: options.clusterAssignments } : {}),
      ...(options.position != null ? { position: options.position } : {}),
    }),
    signal: options.signal,
  });
}

export async function assignToClusters(
  chrom: string,
  start: number,
  end: number,
  peakRegions: Array<PeakRegionWithMode>,
  clusterPatterns: Record<number, number[]>,
  datasetIds: string[],
  spanning: boolean,
  subnucleosomalThreshold: number = 90,
  accessibilityThreshold: number = 0.5,
  options?: {
    sampleSeed?: string;
    clusterFeatureRules?: ClusterFeatureRule[];
    readIds?: Record<string, string[]>;
    signal?: AbortSignal;
    viewports?: Array<{ dataset_id: string; result_key: string; chrom: string; start: number; end: number; read_ids?: string[];
      exclude_read_ids?: string[]; lift_hap?: string; strand?: 'CT' | 'GA' }>;
    /** The model's fit: the server merges the new labels only into a dataset that fit numbered (Codex round 3 #5). */
    labelSpace?: string | null;
    // Non-combinatorial dynamic reassignment: supply centroids + feature-column
    // widths instead of patterns, and reads are assigned to the nearest centroid.
    centroids?: Record<number, number[]>;
    peakWidths?: number[];
    // The fit's molecule metric cohort (cluster_all's cluster_metric_cohort): metric columns rank the view's reads
    // against the fitted reads, for patterns and centroids alike. Absent or empty: against the view's own reads.
    metricCohort?: ClusterMetricCohort;
    // Conservative: a read missing any clustering peak goes to Unassigned.
    overlapMode?: 'conservative' | 'aggressive';
    // Cluster refill: a read farther than this from every cluster (0-1) stays Unassigned (undefined: no cutoff).
    maxDistance?: number;
    // false: change no cluster state (the refill warm-up after a fit); the server stops it when it is aborted.
    publish?: boolean;
  }
): Promise<{ results: Record<string, ClusterResponse & { working_count?: number }> }> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    spanning: spanning.toString()
  });
  const useCentroids = !!options?.centroids && Object.keys(options.centroids).length > 0;
  return fetchJson(`${API_BASE}/assign_to_clusters?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      peak_regions: peakRegions,
      cluster_patterns: clusterPatterns,
      dataset_ids: datasetIds,
      ...(options?.viewports ? { viewports: options.viewports } : {}),
      ...(options?.labelSpace ? { label_space: options.labelSpace } : {}),
      subnucleosomal_threshold: subnucleosomalThreshold,
      accessibility_threshold: accessibilityThreshold,
      sample_seed: options?.sampleSeed ?? null,
      cluster_feature_rules: options?.clusterFeatureRules ?? [],
      ...(options?.readIds ? { read_ids: options.readIds } : {}),
      // Applies to pattern and centroid reassignment alike.
      ...(options?.overlapMode ? { overlap_mode: options.overlapMode } : {}),
      ...(options?.maxDistance != null ? { max_distance: options.maxDistance } : {}),
      ...(options?.publish === false ? { publish: false } : {}),
      ...(useCentroids ? {
        cluster_centroids: options!.centroids,
        cluster_peak_widths: options!.peakWidths ?? [],
      } : {}),
      ...metricCohortField(options?.metricCohort),
    }),
    signal: options?.signal,
    // The refill warm-up (publish: false) runs in the background: not listed in the loading feedback.
    ...(options?.publish === false ? { activity: { quiet: true, background: true } } : {}),
  });
}

export interface ClusterVPlotData {
  matrix: number[][];
  size_min: number;
  size_max: number;
  size_bin: number;
  pos_bin: number;
  normalize?: 'per_cluster' | 'shared';
  /** 'midpoint': each footprint at its centre; 'span': across every position it covers. */
  mode?: VPlotMode;
  /** Each size row over its mean across the window. */
  row_normalize?: boolean;
  layer?: string | null;
}

/** 'midpoint': the traditional V-plot; 'span': "full footprint", each footprint fills the positions it covers. */
export type VPlotMode = 'midpoint' | 'span';

export async function fetchClusterVPlot(
  chrom: string,
  regionStart: number,
  regionEnd: number,
  options?: {
    sizeBin?: number; posBin?: number; sizeMin?: number; sizeMax?: number;
    logNorm?: boolean; smooth?: number;
    layer?: string | null;
    normalize?: 'per_cluster' | 'shared';
    mode?: VPlotMode;
    rowNormalize?: boolean;
    sampleSeed?: string;
    signal?: AbortSignal;
    // Active cluster-tree branch assignments (datasetId -> readId -> cluster).
    clusterAssignments?: Record<string, Record<string, number>>;
    /** A panel on another assembly: its reference's key (panel_genome). */
    panelGenome?: string | null;
  }
): Promise<{ success: boolean; data: Record<string, Record<number, ClusterVPlotData>> }> {
  const params = new URLSearchParams({
    chrom,
    region_start: regionStart.toString(),
    region_end: regionEnd.toString(),
  });
  if (options?.panelGenome) params.set('panel_genome', options.panelGenome);
  return fetchJson(`${API_BASE}/cluster/vplot?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      size_bin: options?.sizeBin ?? 5,
      pos_bin: options?.posBin ?? 5,
      size_min: options?.sizeMin ?? 10,
      size_max: options?.sizeMax ?? 300,
      log_norm: options?.logNorm ?? true,
      smooth: options?.smooth ?? 1.0,
      layer: options?.layer ?? null,
      normalize: options?.normalize ?? 'per_cluster',
      mode: options?.mode ?? 'midpoint',
      row_normalize: options?.rowNormalize ?? false,
      sample_seed: options?.sampleSeed ?? null,
      ...(options?.clusterAssignments ? { cluster_assignments: options.clusterAssignments } : {}),
    }),
    signal: options?.signal,
  });
}

/** The cluster key of a dataset's all-reads matrix (group_by 'all'). */
export const ALL_READS_KEY = -1;

/** One footprint size matrix (raw_values mode): the values themselves, null where the guard leaves a cell blank. */
export interface FootprintSizeData {
  matrix: (number | null)[][];
  /** The box mean's bootstrap interval (Plots summaries, when asked). */
  box_ci?: { lo: number | null; hi: number | null; units: number };
  size_min: number;
  size_max: number;
  size_bin: number;
  pos_bin: number;
  mode: VPlotMode;
  normalization: 'row' | 'column' | 'oe' | 'raw';
  row_min_footprints: number;
  sigma_size_bp: number;
  sigma_pos_bp: number;
  group_by: 'all' | 'cluster';
  n_reads: number;
  n_footprints: number;
  layer?: string | null;
}

/**
 * Footprint size plots (size enrichment or V-plot) through /api/cluster/vplot: per cluster with assignments, or
 * (`groupBy: 'all'`) one matrix per dataset from all its reads, under ALL_READS_KEY. Values come back unscaled.
 */
export async function fetchFootprintSizes(
  chrom: string,
  regionStart: number,
  regionEnd: number,
  options: {
    sizeBin: number; posBin: number; sizeMin: number; sizeMax: number;
    mode: VPlotMode;
    normalization: 'row' | 'column' | 'oe' | 'raw';
    sigmaSizeBp: number; sigmaPosBp: number;
    minFootprints: number;
    layer?: string | null;
    /** 'pooled': every named dataset's reads in one matrix, answered under data.__pooled__[ALL_READS_KEY]. */
    groupBy: 'all' | 'cluster' | 'pooled';
    datasetIds?: string[];
    clusterAssignments?: Record<string, Record<string, number>>;
    sampleSeed?: string;
    panelGenome?: string | null;
    /** Hide reads without footprint calls (false: Min footprints' "All reads, including uncalled"). */
    hideUncalled?: boolean;
    signal?: AbortSignal;
    /** Plots' Random N reads per dataset (stable keys, this seed). */
    readSample?: { n: number; seed: number } | null;
    /** The box mean's seeded bootstrap (Plots summaries): each matrix answers box_ci. */
    boxBootstrap?: { size_from: number; size_to: number; pos_from: number | null; pos_to: number | null; resamples: number; seed: number; transform?: string } | null;
  },
): Promise<{ success: boolean; data: Record<string, Record<number, FootprintSizeData> | { error: string }> }> {
  const params = new URLSearchParams({
    chrom,
    region_start: regionStart.toString(),
    region_end: regionEnd.toString(),
    hide_uncalled: String(options.hideUncalled !== false),
  });
  if (options.panelGenome) params.set('panel_genome', options.panelGenome);
  return fetchJson(`${API_BASE}/cluster/vplot?${params}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      size_bin: options.sizeBin,
      pos_bin: options.posBin,
      size_min: options.sizeMin,
      size_max: options.sizeMax,
      mode: options.mode,
      normalization: options.normalization,
      row_normalize: options.normalization === 'row',
      sigma_size_bp: options.sigmaSizeBp,
      sigma_pos_bp: options.sigmaPosBp,
      row_min_footprints: options.minFootprints,
      log_norm: false,
      raw_values: true,
      layer: options.layer ?? null,
      group_by: options.groupBy,
      sample_seed: options.sampleSeed ?? null,
      ...(options.readSample ? { sample_n: options.readSample.n, sample_seed_int: options.readSample.seed } : {}),
      ...(options.boxBootstrap ? { box_bootstrap: options.boxBootstrap } : {}),
      ...(options.datasetIds?.length ? { dataset_ids: options.datasetIds } : {}),
      ...(options.clusterAssignments ? { cluster_assignments: options.clusterAssignments } : {}),
    }),
    signal: options.signal,
  });
}
