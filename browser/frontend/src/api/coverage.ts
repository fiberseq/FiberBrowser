import { fetchJson, fetchJsonSharedGet, withSortedParams } from './sharedFetch';
import { readPolicyParams } from '../utils/readPolicyParams';

const API_BASE = '/api';

export interface RandomWindowResponse {
  success: boolean;
  chrom?: string;
  start?: number;
  end?: number;
  max_coverage?: number;
  attempts?: number;
  error?: string;
  reason?: FindReadsReason;
  genome?: string | null;
}

/**
 * Why a reads search found nothing (the server's `reason`): no dataset;
 * the dataset has no mapped reads; its reads are all on contigs the loaded
 * genome lacks; none within the loaded genome; the search ran out of time.
 */
export type FindReadsReason = 'no_datasets' | 'no_reads' | 'contig_mismatch' | 'not_found' | 'timeout';

export async function getRandomCoveredWindow(
  span: number,
  minCoverage: number,
  datasetId?: string,
): Promise<RandomWindowResponse> {
  const params = new URLSearchParams({
    span: Math.max(1, Math.round(span)).toString(),
    min_coverage: Math.max(1, Math.round(minCoverage)).toString(),
  });
  if (datasetId) params.set('dataset_id', datasetId);
  // The read track's duplicate / QC-fail toggles: windows of the reads it shows.
  return fetchJson(`${API_BASE}/reads/random_window?${readPolicyParams(params)}`);
}

export interface CoverageResponse {
  coverage: number[];
  max: number;
  /** Reads (molecules) counted in the window: the read panel's reads there before its filters. */
  reads?: number;
  /** Map correspondence accompanies depth, including bins with no mapped bases (distinct from zero reads). */
  live_lift?: LiveLiftCoverage;
}

export interface LiveLiftCoverage {
  haplotypes: Record<string, { depth: Array<number | null> | null; correspondence: number[] }>;
  pooled: { depth: Array<number | null> | null; correspondence: number[]; mode: string };
  hatching: boolean;
}

export interface CoverageLiftOptions {
  liftHap?: string | null;
  liftKey?: string;
  refreshGeneration?: number;
  /** Map-only hatching must never pay for BAM decoding or molecular depth. */
  correspondenceOnly?: boolean;
}

export function coverageQueryKey(params: URLSearchParams): string {
  return withSortedParams(`${API_BASE}/coverage`, params);
}

export async function getCoverage(
  chrom: string,
  start: number,
  end: number,
  bins: number,
  datasetId?: string,
  options?: RequestInit,
  includeDuplicates = false,
  lift?: CoverageLiftOptions,
  includeQcFail = false,
  hideUncalled = true,
  /** The panel's own read filters, sent explicitly (an independent panel's Spanning reads only, Min footprints and
   *  footprint quality can differ from the toolbar's, which requests otherwise carry; Codex r9 M4). */
  panelFilters?: { spanning?: boolean; minFootprints?: number; minFpQuality?: number; strand?: string | null },
): Promise<CoverageResponse> {
  const params = new URLSearchParams({
    chrom,
    start: start.toString(),
    end: end.toString(),
    bins: bins.toString(),
  });
  if (datasetId) params.set('dataset_id', datasetId);
  // Duplicate-flagged molecules count only when the read panel shows them.
  if (includeDuplicates) params.set('include_duplicates', 'true');
  if (lift?.liftHap) params.set('lift_hap', lift.liftHap);
  // Identity and refresh are URL fields as well as hook keys: shared in-flight requests must not cross settings.
  if (lift?.liftKey) params.set('lift_key', lift.liftKey);
  if (lift?.refreshGeneration !== undefined) params.set('refresh_generation', String(lift.refreshGeneration));
  if (lift?.correspondenceOnly) params.set('lift_correspondence_only', 'true');
  if (includeQcFail) params.set('include_qcfail', 'true');
  // Reads without footprint calls count only when the read panel shows them.
  params.set('hide_uncalled', String(hideUncalled));
  if (panelFilters?.spanning !== undefined) params.set('spanning', String(panelFilters.spanning));
  if (panelFilters?.minFootprints !== undefined) params.set('min_footprints', String(Math.max(-1, Math.round(panelFilters.minFootprints))));
  if (panelFilters?.minFpQuality !== undefined) params.set('min_fp_quality', String(Math.round(panelFilters.minFpQuality)));
  // A DAF panel's strand: its coverage counts that strand's reads, as its read track (3.1.4 merge Codex #9).
  if (panelFilters?.strand === 'CT' || panelFilters?.strand === 'GA') params.set('strand', panelFilters.strand);
  return fetchJsonSharedGet(coverageQueryKey(params), options);
}

export interface TopWindow { chrom: string; start: number; end: number; depth: number; /** Narrowed to its reads (fit). */ fitted?: boolean }

export interface TopWindowsResponse {
  success: boolean;
  windows: TopWindow[];
  error?: string;
  reason?: FindReadsReason;
  genome?: string | null;
  /** The search ran out of time: the windows it found by then. */
  partial?: boolean;
}

/** The best-covered windows of this width, deepest first. */
export async function getTopCoveredWindows(span: number, datasetId?: string, n = 20, options?: RequestInit & { fit?: boolean; genome?: string | null }): Promise<TopWindowsResponse> {
  const params = new URLSearchParams({ span: Math.max(1, Math.round(span)).toString(), n: String(n) });
  if (datasetId) params.set('dataset_id', datasetId);
  const { fit, genome, ...init } = options ?? {};
  // A dataset on its own reference: search that reference's contigs.
  if (genome) params.set('panel_genome', genome);
  // Narrow each window to its reads when they cover much less than span (amplicons).
  if (fit) params.set('fit', 'true');
  return fetchJson(`${API_BASE}/reads/top_windows?${readPolicyParams(params)}`, init);
}
