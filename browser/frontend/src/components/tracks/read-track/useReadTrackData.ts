import { maxTerminalGapOf } from '../../../utils/readPolicyKey';
import { effectiveReadLimit } from '../../../features/metaLocus/metaLocusStore';
import { orderIndex, qnameOfId } from '../../../utils/recordKeys';
import { enrichNativeRows } from '../../../features/differences/api';
import { effectiveSignalFilters, keepsSignal } from '../../../utils/signalFilters';
import { useRef, useEffect, useState, useCallback, useMemo } from 'react';
import { getStateKeyMap, getTargetDatasetIds, useBrowserStore } from '../../../stores/browserStore';
import { dominantLabelSpace, modelReassignmentKeys } from '../../../stores/sharedClusterOrder';
import { clusterWindows } from '../../../utils/clusterTargets';
import { dynamicFitCohortKey } from '../../../utils/dynamicClusterCohort';
import { liveLiftViewKey } from '../../../features/liveLift/persistence';
import {
  cancelReadPrefetch,
  compactReadsAllQueryKey,
  compactReadsQueryKey,
  getCompactReads,
  getCompactReadsAll,
  getDeferredSvSummary,
  fullSetParams,
  isPartialReadsAll,
  getLinkedCompactReads,
  linkedCompactReadsQueryKey,
} from '../../../api/readOperations';
import { releaseReadRegions } from '../../../api/loadedReadRegion';
import { READ_TRACK_ACTIVITY } from '../../../api/trackedFetch';
import { formatRequestError } from '../../../utils/networkError';
import { getCoverage, type CoverageLiftOptions, type LiveLiftCoverage } from '../../../api/coverage';
import { getOverlayMarks } from '../../../api/overlays';
import { registerReadSet } from '../../../api/readSets';
import type { CompactRead, FirstPaintInfo, ReadsResponse, SvSummary, WorkingSampling } from './types';
import { SV_MIN_LEN_DEFAULT } from './svDrawing';
import { hydrateDerivedReadLayers } from './derivedLayers';
import { DEBUG } from '../../../stores/utils';
import {
  clusterAssignmentForRead,
  sortRankOf,
  orderDisplayedReads,
  readIdKeys,
  filterReadsByBranchScope,
  filterReadsByReadIdSet,
  stripSegmentSuffix,
} from './readFilter';
import type { ReadDisplayMode, ReadSeparatorMode } from '../../../stores/uiSlice';
import { logPerfTiming, nowMs } from '../../../utils/perfDebug';
import { computeReadRowGap } from './layout';
import { getBrowserPerformanceProfile } from '../../../utils/performanceProfile';
import { batchReadDatasets } from '../../../utils/datasetKinds';
import { fullViewHidesOthers, usePanelActive } from '../../../hooks/usePanelDisplayStore';

/** The lift identity, haplotype and refresh also identify coverage: the same region can now mean other molecules. Duplicate and QC-fail visibility too. */
export function coverageRequestKey(datasetId: string, chrom: string, start: number, end: number, bins: number,
  includeDuplicates = false, lift?: CoverageLiftOptions, includeQcFail = false, hideUncalled = true, readPolicy = ''): string {
  // readPolicy: Min footprints, Min footprint quality and Spanning reads only, which coverage counts under (Codex r8 M2).
  return `${datasetId}|${chrom}:${start}-${end}|${bins}${includeDuplicates ? '|dup' : ''}${includeQcFail ? '|qc' : ''}${hideUncalled ? '' : '|uncalled'}${readPolicy ? `|${readPolicy}` : ''}`
    + (lift ? `|${JSON.stringify([lift.liftHap ?? '', lift.liftKey ?? '', lift.refreshGeneration])}` : '');
}

const EMPTY_OVERLAY_MARKS: Record<string, Record<string, number[]>> = {};
import { normalizeAnnotationLayer } from '../../../utils/layerAliases';
import { minFootprintsHidesUncalled } from '../../../stores/uiSlice';
import { fetchReadPolicy, type FetchPolicy } from '../../../hooks/useQualityFilterSync';

const SET_KEY_SEPARATOR = '\u0001';
const DEFAULT_ALL_READS_DISPLAY_CAP = 2_000;
const MAX_QUERY_FILTER_IDS = 5_000;
const MAX_QUERY_FILTER_BYTES = 32_000;
// Must stay <= services/read_sets.py MAX_IDS (500,000) so filter_set registration never 400s.
export const MAX_REGISTERED_FILTER_IDS = 500_000;

function sortedSetValues(values?: Set<string | number> | null): string[] {
  if (!values || values.size === 0) return [];
  return Array.from(values, value => String(value)).sort();
}

function sortedSetKey(values?: Set<string | number> | null): string {
  return sortedSetValues(values).join(SET_KEY_SEPARATOR);
}

export function requestFilterParamFromSets(...sets: Array<Set<string> | null | undefined>): string {
  const activeSets = sets
    .map(normalizeRequestReadIds)
    .filter((set): set is Set<string> => !!set && set.size > 0);
  if (activeSets.length === 0) return '';

  const [smallest, ...rest] = [...activeSets].sort((a, b) => a.size - b.size);
  if (smallest.size > MAX_QUERY_FILTER_IDS) return '';

  const ids = Array.from(smallest).filter(id => rest.every(set => set.has(id)));
  if (ids.length === 0 || ids.length > MAX_QUERY_FILTER_IDS || ids.some(id => id.includes(','))) return '';
  const param = ids.sort().join(',');
  // URLSearchParams escapes commas, slashes, and other QNAME characters. Cap
  // the encoded query, not just the ID count, to avoid HTTP 414/431 failures.
  if (new URLSearchParams({ filter_ids: param }).toString().length > MAX_QUERY_FILTER_BYTES) return '';
  return param;
}

/**
 * The ids of a filter too large for filter_ids (the same intersection), for a registered read set (filter_set):
 * a split panel's subset of thousands of reads. Null when there is no filter or it fits filter_ids.
 */
export function largeRequestFilterIds(...sets: Array<Set<string> | null | undefined>): string[] | null {
  if (requestFilterParamFromSets(...sets) !== '') return null;
  const activeSets = sets.map(normalizeRequestReadIds).filter((set): set is Set<string> => !!set && set.size > 0);
  if (activeSets.length === 0) return null;
  const [smallest, ...rest] = [...activeSets].sort((a, b) => a.size - b.size);
  if (smallest.size > MAX_REGISTERED_FILTER_IDS) return null;
  const ids = Array.from(smallest).filter(id => rest.every(set => set.has(id)));
  if (!ids.length || ids.length > MAX_REGISTERED_FILTER_IDS) return null;
  return ids.sort();
}

/** A short key for a list of ids (FNV-1a over the names, with the count). */
export function idsKey(ids: string[]): string {
  let h = 2166136261;
  for (const id of ids) { for (let i = 0; i < id.length; i++) h = Math.imul(h ^ id.charCodeAt(i), 16777619); h = Math.imul(h ^ 10, 16777619); }
  return `${ids.length}:${(h >>> 0).toString(36)}`;
}

/** Whether a read filter fits in a request's filter_ids (else the server sees every read). */
export function readFilterFitsRequest(ids?: Set<string> | null): boolean {
  return requestFilterParamFromSets(ids) !== '';
}

export function normalizeRequestReadIds(
  values?: Set<string> | null,
): Set<string> | null {
  if (!values || values.size === 0) return null;
  // A lifted row's cohort identity or record key (JSON, with commas) cannot travel in comma-separated filter_ids:
  // the server would split it and match nothing, so the panel drew no reads. Its QNAME pre-filters on the server;
  // the exact identity is matched here (filterReadsByReadIdSet, readIdKeys).
  return new Set(Array.from(values, value => {
    const text = String(value);
    return text.startsWith('lift-cohort:v1 ') || text.startsWith('lift-record:v1 ') ? qnameOfId(text) : text.replace(/_\d+$/, '');
  }));
}

/** Whether a read-ID set carries identities that ``normalizeRequestReadIds`` or
 * ``stripSegmentSuffix`` collapses lossily (placement-specific live-lift IDs or
 * numeric-suffix QNAMEs like ``read_1``). Native qualified ``alignment-record:...``
 * IDs travel losslessly through registered ``filter_set`` arrays (Round 22 M6). */
export function hasLossyNormalizedIds(values?: Set<string> | null): boolean {
  if (!values || values.size === 0) return false;
  for (const value of values) {
    const text = String(value);
    if (text.startsWith('lift-cohort:v1 ') || text.startsWith('lift-record:v1 ')) return true;
    if (!text.startsWith('alignment-record:') && (text.includes(',') || /_\d+$/.test(text))) return true;
  }
  return false;
}

/** Exact filter_ids parameter preserving numeric-suffix QNAMEs (no _\d+$ stripping; Round 23 M3). */
function exactRequestFilterParam(values?: Set<string> | null): string {
  if (!values || values.size === 0 || values.size > MAX_QUERY_FILTER_IDS) return '';
  const ids = Array.from(values, value => String(value)).sort();
  if (ids.length === 0 || ids.some(id => id.includes(','))) return '';
  const param = ids.join(',');
  if (new URLSearchParams({ filter_ids: param }).toString().length > MAX_QUERY_FILTER_BYTES) return '';
  return param;
}

/** Exact filter_set ID list preserving numeric-suffix QNAMEs when too large or comma-bearing for filter_ids. */
function exactLargeFilterIds(values?: Set<string> | null): string[] | null {
  if (!values || values.size === 0 || values.size > MAX_REGISTERED_FILTER_IDS) return null;
  if (exactRequestFilterParam(values) !== '') return null;
  return Array.from(values, value => String(value)).sort();
}

/** Whether a read-ID set carries numeric-suffix QNAMEs (e.g. ``r_99``) that strip to a shared base on the server. */
function hasNumericSuffixQnames(values?: Set<string> | null): boolean {
  if (!values || values.size === 0) return false;
  for (const value of values) {
    const text = String(value);
    if (!text.startsWith('alignment-record:') && !text.startsWith('lift-cohort:v1 ') && !text.startsWith('lift-record:v1 ') && /_\d+$/.test(text)) {
      return true;
    }
  }
  return false;
}

/** Whether a read-ID set carries placement-specific live-lift identities that
 * ``normalizeRequestReadIds`` collapses to bare QNAMEs. */
export function hasExactLiftedIds(values?: Set<string> | null): boolean {
  if (!values || values.size === 0) return false;
  for (const value of values) {
    const text = String(value);
    if (text.startsWith('lift-cohort:v1 ') || text.startsWith('lift-record:v1 ')) return true;
  }
  return false;
}

export function clusterCohortNeedsFullPool(
  cohortIds: Set<string> | null | undefined,
  requestFilterParam: string,
): boolean {
  return !!cohortIds && cohortIds.size > 0 && !requestFilterParam;
}

/** Whether a clustered panel still needs an uncapped pool:
 * - Focused/branched cohorts that could not use filter_ids/filter_set (e.g.
 *   lifted placement identities) keep the full-pool fallback.
 * - Unfocused panels with dynamicClustering ON stay capped once the cohort
 *   exceeds cappedFetchLimit (so panning streams max_reads rows instead of 50k+).
 * - Stable (non-dynamic) unfocused panels route large cohorts via filter_set
 *   when plain QNAMEs, and keep the full-pool fallback only if normalization
 *   would lose lifted placement identity or when filter_set was not used. */
export function resolveClusterPoolScope(
  focusedIds: Set<string> | null | undefined,
  branchScopeActive: boolean,
  clusteredIds: Set<string> | null | undefined,
  cappedFetchLimit: number,
  dynamicClustering = false,
): Set<string> | null {
  if (focusedIds) return focusedIds;
  if (branchScopeActive) return null;
  if (!clusteredIds || clusteredIds.size === 0) return null;
  if (dynamicClustering) {
    return cappedFetchLimit > 0 && clusteredIds.size <= cappedFetchLimit ? clusteredIds : null;
  }
  return clusteredIds;
}

export function canBatchReadDatasets(
  datasetCount: number,
  needsCigar: boolean,
  requestFilterParam: string,
  clusteredIds: Set<string> | null | undefined,
  preferIndividual = false,
): boolean {
  return datasetCount > 1
    && !preferIndividual
    && !needsCigar
    && !requestFilterParam
    && (!clusteredIds || clusteredIds.size === 0);
}

/** Layers whose rows also depend on the dataset's regularity tiles and patches (services/nuc). */
const REGULARITY_LAYERS = new Set(['nucreg', 'nucpatch']);

/** The request names a layer built from regularity tiles or patches. */
export function carriesRegularityLayer(layers: readonly string[] | null | undefined): boolean {
  return (layers ?? []).some(name => REGULARITY_LAYERS.has(name));
}

/** What a dataset's rows come from, for read request keys: its source identity, and its regularity identity only
 * when the rows carry nucreg or nucpatch (regularity computed for a view never reloads the other rows). */
/** The panel's ``sv_hidden_reads`` (sorted JSON) when it asks for an SV summary and hides reads; '' otherwise (merge
 *  audit 63 Codex 32 r3 #1, #15: the band and the panel's feed leave out the reads the panel hides). */
export function svHiddenParam(svSummaryEnabled: boolean, excludeIds: Set<string> | undefined): string {
  return svSummaryEnabled && excludeIds && excludeIds.size > 0 ? JSON.stringify([...excludeIds].sort()) : '';
}

export function readRowsIdentity(
  d: { id: string; source_identity?: string; regularity_identity?: string; paths?: string[]; path?: string },
  withRegularity: boolean,
): unknown {
  const source = d.source_identity ?? d.paths ?? d.path ?? d.id;
  return withRegularity && d.regularity_identity ? [source, d.regularity_identity] : source;
}

export function displayCapacity(
  height: number,
  readRowHeight: number | 'auto',
  readSeparatorMode: ReadSeparatorMode,
  readSeparatorMinHeight: number,
  readSeparatorWidth: number,
): number {
  // height is the actual logical space for rows, excluding header/histogram.
  // Never impose a minimum that exceeds the visible viewport at larger UI sizes.
  const trackHeight = Math.max(0, height);
  if (readRowHeight === 'auto') return Math.max(1, Math.floor(trackHeight));
  return Math.max(1, Math.floor(
    trackHeight / (readRowHeight + computeReadRowGap(
      readRowHeight,
      readSeparatorMode,
      readSeparatorMinHeight,
      readSeparatorWidth,
    )),
  ));
}

function stableDisplayHash(value: string): number {
  let hash = 2166136261;
  for (let i = 0; i < value.length; i++) {
    hash ^= value.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

function sampleReadsForFit(reads: CompactRead[], limit: number, seed: string): CompactRead[] {
  if (limit <= 0) return [];
  if (reads.length <= limit) return reads;
  return reads
    .map((read, index) => ({
      read,
      index,
      hash: stableDisplayHash(`${seed}:${read.analysis_id ?? read.id}`),
    }))
    .sort((a, b) => a.hash - b.hash || a.index - b.index)
    .slice(0, limit)
    .sort((a, b) => a.index - b.index)
    .map(item => item.read);
}

/**
 * The display sample plus the pinned reads it lacks (a read gone to by name),
 * in the order of `pool` (the sorted reads), so the pinned read sits among its
 * neighbours.
 */
export function keepPinnedReads(sample: CompactRead[], pool: CompactRead[], pinned: readonly string[] | string): CompactRead[] {
  const list = Array.isArray(pinned)
    ? pinned.filter(Boolean)
    : (typeof pinned === 'string' && pinned ? pinned.split(',').filter(Boolean) : []);
  if (list.length === 0 || sample.length === pool.length) return sample;
  const pins = new Set(list);
  const kept = new Set(sample.map(r => r.analysis_id ?? r.id));
  const missing = pool.filter(r => !kept.has(r.analysis_id ?? r.id)
    && readIdKeys(r).some(id => pins.has(id) || pins.has(stripSegmentSuffix(id))));
  if (!missing.length) return sample;
  for (const r of missing) kept.add(r.analysis_id ?? r.id);
  return pool.filter(r => kept.has(r.analysis_id ?? r.id));
}

const EMPTY_PINS: readonly string[] = [];

function encodePinIdsParam(pins: readonly string[] | undefined): string {
  const clean = (pins ?? []).filter(Boolean);
  if (clean.length === 0) return '';
  if (clean.some(id => id.includes(',') || id.trim().startsWith('['))) {
    return JSON.stringify(clean);
  }
  return clean.join(',');
}

export function makeDataViewportKey(
  chrom: string,
  start: number,
  end: number,
  datasetId: string,
  linkedSessionId?: string,
  linkedRegion?: string,
  readStrand?: string | null,
  liftHap?: string | null,
): string {
  // The strand (and a live-lift panel's haplotype) is part of what the loaded reads are (switching it makes them stale).
  return [chrom, start, end, datasetId, linkedSessionId ?? '', linkedRegion ?? '', readStrand ?? ''].join('|')
    + (liftHap ? `|hap:${liftHap}` : '');
}

interface UseReadTrackDataParams {
  stateKey?: string;
  /** DAF-seq panel shown for one strand (CT or GA); the server filters the reads. */
  readStrand?: 'CT' | 'GA' | null;
  /** Live-lift panel shown for one haplotype ('MAT'/'PAT'); the server filters the rows (a rule, not ids). */
  liftHap?: string | null;
  chrom: string;
  start: number;
  end: number;
  datasetId: string;
  spanningOnly: boolean;
  width: number;
  height: number;
  isBAM: boolean;
  needsMethylation: boolean;
  needsLayers: boolean;
  requestedLayers: string[];
  needsLayerQualities: boolean;
  batchNeedsMethylation?: boolean;
  batchRequestedLayers?: string[];
  batchNeedsLayerQualities?: boolean;
  useServerMetaprofile: boolean;
  serverMetaprofileLayers: string[];
  needsCigar: boolean;
  needsMismatches?: boolean;
  fillSmallGaps: boolean;
  fillGapSize: number;
  hideTerminalGaps: boolean;
  terminalGapThreshold: number;
  minFpQuality: number;
  minFootprints: number;
  showDuplicateReads: boolean;
  showQcFailReads?: boolean;
  downsampleCount: number | null;
  readDisplayMode: ReadDisplayMode;
  allReadsDisplayCap: number;
  backgroundReadCap: number | null;
  readRowHeight: number | 'auto';
  readSeparatorMode: ReadSeparatorMode;
  readSeparatorMinHeight: number;
  readSeparatorWidth: number;
  exportMatchedReadCount: number | null;
  exportMatchedReadFetchCount: number | null;
  legacyLayerInference: boolean;
  legacyNucMinSize: number;
  hasPushedReads: boolean;
  jupyterPushedReads: unknown[] | null;
  overrideFilteredIds?: Set<string>;
  linkedSessionId?: string;
  linkedRegion?: 'x' | 'y';
  linkedSortBy?: 'x' | 'y';
  panelLabel?: string;
  hasClusterFocus: boolean;
  myClusterFocus: Set<number> | null;
  hasFilter: boolean;
  myFilteredReadIds: Set<string> | null | undefined;
  // For display reads derivation
  myClusterAssignments: Record<string, number>;
  myClusterOrder: number[];
  myReadSortOrder: string[];
  hasCluster: boolean;
  myJupyterOrder: string[];
  hasJupyterFilter: boolean;
  jupyterFilterSet: Set<string> | null;
  linkedFilteredIds?: Set<string> | null;
  excludeIds?: Set<string>;
  branchReadIds?: Set<string> | null;
  branchReadScopeActive?: boolean;
  rootClusterFocusReadIds?: Set<string> | null;
  clusteredReadIds?: Set<string> | null;
  /** Reads the display sample keeps when in view (a read gone to by name): server and client sampling. */
  pinnedReadIds?: string[];
  /** Smallest SV (bp) in each read's `sv` events and the SV summary (fb-n9-sv). */
  minSvLen?: number;
  /** Separate split-panel membership when combined with an opaque-ID panel filter (Round 21 M4). */
  splitFilteredReadIds?: Set<string> | null;
  /** Ask for the SV summary across the reads in view (the SV display is on). */
  svSummaryEnabled?: boolean;
}

interface CompactAllReadsResponse {
  width: number;
  datasets: Record<string, ReadsResponse>;
  sample_seed?: string;
  server_elapsed_ms?: number;
}

/**
 * What a layer newly listed by a read response does to its toggle: true (switched on), false (an opt-in toggle,
 * written off), or null (left unset). The nucleosome layers (size classes, array segments) show a dataset's
 * nucleosome outputs until the user turns them off. Regularity and patches stay unset: their tiles are computed on
 * demand and the Regularity view / its patch section switch them on unless the user chose ("absent → on"). Writing
 * them off here would make the lane depend on whether a read response or the panel arrived first.
 */
export function discoveredLayerDefault(key: string): boolean | null {
  if (key === 'nucreg' || key === 'nucpatch') return null;
  return key === 'nuc' || key === 'tf' || key === 'nucsz' || key === 'nucseg';
}

/** A deferred SV summary's follow-up: the load's request, its summary key, and how to register its read set again. */
interface DeferredSvRequest {
  params: URLSearchParams;
  key: string | null;
  reregister: (() => Promise<string>) | null;
}

export function useReadTrackData(params: UseReadTrackDataParams) {
  const {
    stateKey, readStrand, liftHap,
    chrom, start, end, datasetId, spanningOnly, width, height, isBAM,
    needsMethylation, needsLayers, requestedLayers, needsLayerQualities, batchNeedsMethylation, batchRequestedLayers, batchNeedsLayerQualities,
    useServerMetaprofile, serverMetaprofileLayers,
    needsCigar, needsMismatches = true, fillSmallGaps, fillGapSize, hideTerminalGaps,
    terminalGapThreshold, minFpQuality, minFootprints, showDuplicateReads, showQcFailReads = false, downsampleCount, readDisplayMode, allReadsDisplayCap, backgroundReadCap, readRowHeight,
    readSeparatorMode, readSeparatorMinHeight, readSeparatorWidth,
    exportMatchedReadCount, exportMatchedReadFetchCount,
    legacyLayerInference, legacyNucMinSize,
    hasPushedReads, jupyterPushedReads, overrideFilteredIds,
    linkedSessionId, linkedRegion, linkedSortBy, panelLabel,
    hasClusterFocus, myClusterFocus, hasFilter, myFilteredReadIds, splitFilteredReadIds,
    myClusterAssignments, myClusterOrder, myReadSortOrder, hasCluster,
    myJupyterOrder, hasJupyterFilter, jupyterFilterSet,
    linkedFilteredIds, excludeIds, branchReadIds, branchReadScopeActive,
    rootClusterFocusReadIds, clusteredReadIds, pinnedReadIds,
    minSvLen = SV_MIN_LEN_DEFAULT, svSummaryEnabled = true,
  } = params;
  // Min footprints hides reads without footprint calls at every threshold but its last
  // choice, "All reads, including uncalled" (MIN_FOOTPRINTS_ALL_READS).
  const hideUncalledReads = minFootprintsHidesUncalled(minFootprints);
  const pinnedList = pinnedReadIds ?? EMPTY_PINS;
  const pinnedKey = encodePinIdsParam(pinnedList);

  // Watch refreshGeneration so triggerRefresh() (crash recovery, undo/redo) re-fetches reads
  const conflictOptions = useBrowserStore(s => s.svConflictOptions);
  const conflictOptionsKey = JSON.stringify(conflictOptions);
  // The panel's reads hidden with Hide read: its SV summary (the band and the panel's feed) leaves them out, as the
  // rows do (merge audit 63 Codex 32 r3 #1, #15); sent only with the summary, so a Hide read refetches only then.
  const svHiddenKey = svHiddenParam(svSummaryEnabled, excludeIds);
  // Inert unless a loaded dataset carries signal tags (the filters are not offered then).
  const signalFilters = useBrowserStore(effectiveSignalFilters);
  const refreshGeneration = useBrowserStore(s => s.refreshGeneration);
  // Hide terminal gaps' Max gap: the coverage counts the reads it shows (3.1.4), so it is part of the coverage's identity.
  const coverageGap = maxTerminalGapOf({ hideTerminalGaps, terminalGapThreshold });
  const liftKey = useBrowserStore(s => s.datasets.find(d => d.id === datasetId)?.live_lift?.key);
  const insertionIds = useBrowserStore(s => {
    const panel = s.panels.find(p => p.datasetId === datasetId && (p.stateKey ?? p.datasetId) === (stateKey ?? datasetId));
    return (s.liveLiftExpansions?.[liveLiftViewKey(panel)] ?? [])
      .filter(e => (e.datasetId === datasetId || e.associate_native && s.datasets.find(d=>d.id===datasetId)?.data_type==='bam') && e.chrom === chrom && e.pos >= start && e.pos <= end)
      .flatMap(e => e.alleles?.map(a => a.ins_id) ?? [e.ins_id]).sort().join(',');
  });
  const associationRevision=useBrowserStore(s=>JSON.stringify(Object.values(s.liveLiftExpansions??{}).flat().map(c=>[c.ins_id,c.associate_native])));
  useEffect(() => {
    useBrowserStore.getState().setSignalCounts(stateKey ?? datasetId, null);
    return () => { useBrowserStore.getState().setSignalCounts(stateKey ?? datasetId, null); };
  }, [stateKey, datasetId, chrom, start, end, refreshGeneration]);
  // The meta-locus's whole window is one locus (features/metaLocus): its reads are fetched however wide it is.
  const maxRegionForReads = useBrowserStore(s => effectiveReadLimit(chrom, s.maxRegionForReads));
  const sampleSeed = useBrowserStore(s => s.analysisSampleSeed);
  // The read-end footprint setting the server has confirmed: part of each read
  // URL, so a request made before the server switched is never reused after.
  const readEndFootprints = useBrowserStore(s => (s.appliedHideShortEndFootprints ? 'hide' : 'show'));
  const batchDatasetIds = useBrowserStore(s => batchReadDatasets(s.datasets, datasetId).map(d => d.id).sort().join(','));
  // (Layers asked for without names are every layer: regularity included.)
  const batchLayerNames = batchRequestedLayers ?? requestedLayers;
  const batchCarriesRegularity = carriesRegularityLayer(batchLayerNames)
    || (batchLayerNames.length === 0 && Boolean(batchNeedsLayerQualities ?? needsLayerQualities));
  const batchSourceIdentity = useBrowserStore(s => JSON.stringify(batchReadDatasets(s.datasets, datasetId)
    .map(d => [d.id, readRowsIdentity(d, batchCarriesRegularity)])
    .sort(([a], [b]) => String(a).localeCompare(String(b)))));
  const batchNeedsSvSummary = useBrowserStore(s => s.svDisplayEnabled && s.datasets.some(d => d.data_type === 'bam'));
  // A panel at its own locus (a copy elsewhere) fetches only its dataset: the
  // combined request would load every dataset at that locus for nothing.
  const showsMainView = useBrowserStore(s => s.chrom === chrom && s.start === start && s.end === end);
  // "Load all": every read in view, not the deep view's display sample.
  const loadAllReads = useBrowserStore(s => Boolean(s.loadAllReads?.[datasetId]));

  // Hidden by full view (PanelActiveContext): no read or coverage request starts while hidden. A request skipped then
  // runs once when the panel is shown again; nothing skipped (no change meanwhile): nothing is asked again.
  const panelActive = usePanelActive();
  const activeRef = useRef(panelActive);
  activeRef.current = panelActive;
  const skippedReadsRef = useRef(false);
  const skippedCoverageRef = useRef(false);
  const [revealTick, setRevealTick] = useState(0);
  const [coverageRevealTick, setCoverageRevealTick] = useState(0);
  useEffect(() => {
    if (!panelActive) return;
    if (skippedReadsRef.current) { skippedReadsRef.current = false; setRevealTick(t => t + 1); }
    if (skippedCoverageRef.current) { skippedCoverageRef.current = false; setCoverageRevealTick(t => t + 1); }
  }, [panelActive]);

  const [reads, setReads] = useState<CompactRead[]>([]);
  const [totalReads, setTotalReads] = useState(0);
  const [totalOverlappingReads, setTotalOverlappingReads] = useState(0);
  const [totalSpanningReads, setTotalSpanningReads] = useState(0);
  const [workingReads, setWorkingReads] = useState(0);
  /** Reads in view the Min footprints filter hid (only when it hid them all). */
  const [hiddenByMinFootprints, setHiddenByMinFootprints] = useState(0);
  /** A deep view's reads were sampled on the server: how many of how many. */
  const [workingSampling, setWorkingSampling] = useState<WorkingSampling | null>(null);
  /** The alignments in the request's scope before the read filters (the server's signal counts: primary alignments
   * passing the signal filters, before Min footprints / FP quality), when the load was not sampled and not a first
   * paint. Lets the panel count what the user's read filters hide the same way in full and sampled loads. */
  const [inScopeBeforeFilters, setInScopeBeforeFilters] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [hasMethylationData, setHasMethylationData] = useState(false);
  const [warning, setWarning] = useState<string | null>(null);
  /** The latest read request failed: the reads held are another view's. */
  const [fetchFailed, setFetchFailed] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [fullSetFailed, setFullSetFailed] = useState(false);
  const [dataViewportKey, setDataViewportKey] = useState('');
  const [serverMetaprofile, setServerMetaprofile] = useState<ReadsResponse['metaprofile'] | null>(null);
  /** SV clusters across the reads in view (server-side, before display sampling). */
  const [svSummary, setSvSummary] = useState<SvSummary | null>(null);
  /** The SV summary a large named load left out (sv_summary_deferred), fetched next by its own effect: a re-run of
   * the read effect for the same request (a height change when the band goes) never abandons it. */
  const [deferredSv, setDeferredSv] = useState<DeferredSvRequest | null>(null);
  /** That follow-up is in flight (exports wait for it). */
  const [svSummaryPending, setSvSummaryPending] = useState(false);
  const staleSvReloadRef = useRef<string | null>(null);
  /** A partial first paint is shown: the rest of the view's reads are loading. */
  const [firstPaint, setFirstPaint] = useState<FirstPaintInfo | null>(null);
  /** The request whose first paint is shown while its full set loads (a re-run for it goes straight to the full set). */
  const partialRequestKeyRef = useRef<string | null>(null);
  /** The view (makeDataViewportKey) whose rows are drawn now: a request for the same view with other layers or settings
   * keeps them drawn until its own rows arrive, without a first paint (that is for a new locus). */
  const shownViewKeyRef = useRef<string | null>(null);
  const [fulfilledReadFetchCount, setFulfilledReadFetchCount] = useState(0);

  // Zoomed-out coverage data
  // Zoomed-out coverage, tagged with the request it answers: another region's
  // (still loading here, or failed) is never shown under this one's axis.
  const [coverage, setCoverage] = useState<{ key: string; data: number[]; max: number; reads: number | null;
    live_lift?: LiveLiftCoverage } | null>(null);

  // Track the last completed compact-read request. Store/layout updates can
  // re-run this hook without changing the actual API request; avoid logging and
  // recomputing the same backend working set unless refreshGeneration changes.
  // The completed request's rows: its key and the policy it was answered under (Codex r5 H5: reuse keeps that provenance).
  const lastCompletedRequestRef = useRef<{ key: string; refreshGeneration: number; policy?: FetchPolicy } | null>(null);

  // Track fetch generations to ensure data-viewport alignment
  const fetchSequenceRef = useRef(0);
  const currentDataSequenceRef = useRef(0);
  /** The read policy the current data was fetched under (undefined: unknown). */
  const dataPolicyRef = useRef<FetchPolicy | undefined>(undefined);
  // The same, as state: "this request's data is current" is a render signal too (integ/fb35 smoke: a refetch
  // deduplicated after an await, e.g. registerReadSet for a large split panel, made the data current with no
  // render, and the metaprofile effect that had bailed on the stale sequence never ran again).
  const [dataSequence, setDataSequence] = useState(0);
  const requestedLayersKey = requestedLayers.join(SET_KEY_SEPARATOR);
  const batchRequestedLayersKey = (batchRequestedLayers ?? requestedLayers).join(SET_KEY_SEPARATOR);
  const serverMetaprofileLayersKey = serverMetaprofileLayers.join(SET_KEY_SEPARATOR);
  const overrideFilteredIdsKey = sortedSetKey(overrideFilteredIds);
  const rootClusterFocusReadIdsKey = sortedSetKey(rootClusterFocusReadIds);
  const rootClusterFocusRequestIds = useMemo(
    () => normalizeRequestReadIds(rootClusterFocusReadIds),
    [rootClusterFocusReadIdsKey, rootClusterFocusReadIds],
  );
  const panelKey = stateKey ?? datasetId;
  // Panel-level dynamic reassignment eligibility (mirrors Browser.tsx lines 693-706
  // exactly so excluded panels keep their stable clustered cohort).
  const panelDynamicallyReassigned = useBrowserStore(s => {
    if (!s.dynamicClustering || !showsMainView || linkedSessionId || branchReadScopeActive) return false;
    const hasModel = Object.keys(s.clusterPatterns ?? {}).length > 0 || Object.keys(s.clusterCentroids ?? {}).length > 0;
    if (!hasModel || !(s.clusterPeakRegions?.length)) return false;
    const targetIds = getTargetDatasetIds(s.selectedDatasets, s.panels, s.datasets);
    const targetKeyMap = getStateKeyMap(s.selectedDatasets, s.panels, s.datasets);
    const modelSpace = s.clusterModelLabelSpace ?? dominantLabelSpace(s, Object.values(targetKeyMap).flat());
    const keyMap = modelReassignmentKeys(targetKeyMap, s, modelSpace);
    const eligibleDsIds = targetIds.filter(id => keyMap[id]?.length);
    if (!eligibleDsIds.includes(datasetId)) return false;
    const allowedKeys = new Set(Object.values(keyMap).flat());
    if (!allowedKeys.has(panelKey)) return false;
    return clusterWindows(s, eligibleDsIds).some(w => w.result_key === panelKey);
  });
  // At a displayed_only_v1 fit's own saved viewport (before navigating away or expanding
  // this dataset's display-cohort settings), keep requesting the exact saved fitted-ID
  // cohort so transitioning out of server metaprofile mode never replaces the fitted reads
  // with a different sample or includes later pan additions.
  const displayedOnlyPrep = useBrowserStore(s => s.clusterPreparationSamples?.[panelKey]);
  const currentDatasetFitCohortKey = useBrowserStore(s => dynamicFitCohortKey(s, datasetId, pinnedReadIds ?? []));
  const atDisplayedOnlyFitViewport = Boolean(
    displayedOnlyPrep
    && displayedOnlyPrep.method === 'displayed_only_v1'
    && displayedOnlyPrep.chrom === chrom
    && displayedOnlyPrep.start === start
    && displayedOnlyPrep.end === end
    && (!displayedOnlyPrep.fit_cohort_key || displayedOnlyPrep.fit_cohort_key === currentDatasetFitCohortKey)
    && (!displayedOnlyPrep.sample_seed || displayedOnlyPrep.sample_seed === (sampleSeed || '')),
  );
  const savedFitActive = atDisplayedOnlyFitViewport && hasCluster && !hasClusterFocus && !branchReadScopeActive;
  const savedFitReadIds = useMemo(() => {
    if (!savedFitActive) return null;
    if (displayedOnlyPrep?.fitted_read_ids && displayedOnlyPrep.fitted_read_ids.length > 0) {
      return new Set(displayedOnlyPrep.fitted_read_ids);
    }
    return clusteredReadIds && clusteredReadIds.size > 0 ? clusteredReadIds : null;
  }, [savedFitActive, displayedOnlyPrep?.fitted_read_ids, clusteredReadIds]);
  const effectiveClusteredIds = savedFitActive ? savedFitReadIds : clusteredReadIds;
  // Only placement-specific live-lift IDs are lossy; native numeric-suffix/comma IDs
  // travel losslessly with exact_filter_ids=true (Round 25 M1).
  const savedFitLossyIds = savedFitActive && hasExactLiftedIds(savedFitReadIds);
  const displayMax = Math.max(1, Math.min(200_000, allReadsDisplayCap || DEFAULT_ALL_READS_DISPLAY_CAP));
  const profileCap = backgroundReadCap == null
    ? 0
    : Math.max(1, Math.min(1_000_000, backgroundReadCap));
  const desiredDisplayCount = exportMatchedReadFetchCount != null
    ? Math.min(exportMatchedReadFetchCount, displayMax)
    : readDisplayMode === 'all'
      ? displayMax
      : Math.min(
        downsampleCount && downsampleCount > 0 ? downsampleCount : Number.POSITIVE_INFINITY,
        displayCapacity(height, readRowHeight, readSeparatorMode, readSeparatorMinHeight, readSeparatorWidth),
        displayMax,
      );
  const displayFetchCap = Math.max(1, Math.floor(desiredDisplayCount));
  const cappedFetchLimit = useServerMetaprofile
    ? displayFetchCap
    : profileCap === 0
      ? 0
      : Math.max(profileCap, displayFetchCap);
  const hasOtherScopeFilter = Boolean(
    overrideFilteredIds != null
    || splitFilteredReadIds != null
    || branchReadScopeActive
    || hasFilter
    || hasJupyterFilter
    || (rootClusterFocusReadIds && rootClusterFocusReadIds.size > 0),
  );
  // When a panel is dynamically reassigned and has no focus/branch/read filter,
  // never restrict the read fetch to the previous viewport's clusteredReadIds
  // (whether 500 or 50,000 IDs): panning wants the new viewport's sampled reads
  // straight from compact_all while dynamic reassignment colors them in place.
  // Exception: at a displayed_only_v1 fit's unchanged saved viewport, preserve
  // the exact fitted display cohort until navigation or an intentional cohort change.
  const unfilteredDynamic = !hasOtherScopeFilter
    && !savedFitActive
    && panelDynamicallyReassigned
    && Boolean(effectiveClusteredIds && effectiveClusteredIds.size > 0);
  const largeUnfilteredDynamic = unfilteredDynamic && Boolean(effectiveClusteredIds && effectiveClusteredIds.size > MAX_QUERY_FILTER_IDS);
  const largeUnfilteredWithinCap = Boolean(
    largeUnfilteredDynamic && effectiveClusteredIds && cappedFetchLimit > 0 && effectiveClusteredIds.size <= cappedFetchLimit,
  );
  const clusteredReadIdsKey = unfilteredDynamic
    ? (largeUnfilteredDynamic ? `large-unfiltered:${largeUnfilteredWithinCap ? 'within' : 'over'}` : 'dynamic-unfiltered')
    : sortedSetKey(effectiveClusteredIds);
  const clusteredRequestIds = useMemo(
    () => (unfilteredDynamic || savedFitLossyIds ? null : normalizeRequestReadIds(effectiveClusteredIds)),
    [unfilteredDynamic, savedFitLossyIds, clusteredReadIdsKey, effectiveClusteredIds],
  );
  const branchReadIdsKey = sortedSetKey(branchReadIds);
  // Mixed qualified (alignment-record / live-lift) + QNAME scope restrictions cannot be safely
  // pre-intersected by string equality before the server fetch (Round 20 M3 / Round 21 M3-M5).
  // Use a single cluster-derived set (branch_ids / rootClusterFocusReadIds are already subsets of
  // effectiveClusteredIds in the same identity namespace) so focused qualified clusters without a
  // conflicting filter keep using exact filter_set instead of falling back to an unrestricted fetch.
  const hasOpaqueQualifiedId = (values?: Set<string> | null): boolean => {
    if (!values || values.size === 0) return false;
    for (const value of values) {
      const text = String(value);
      if (text.startsWith('alignment-record:') || text.startsWith('lift-cohort:v1 ') || text.startsWith('lift-record:v1 ')) return true;
    }
    return false;
  };
  const isPureQualifiedSet = (values?: Set<string> | null): boolean => {
    if (!values || values.size === 0) return false;
    for (const value of values) {
      if (!String(value).startsWith('alignment-record:')) return false;
    }
    return true;
  };
  const clusterScopeSet = branchReadScopeActive
    ? (branchReadIds ?? new Set<string>())
    : (hasClusterFocus && rootClusterFocusReadIds)
      ? rootClusterFocusReadIds
      : (!unfilteredDynamic && effectiveClusteredIds && effectiveClusteredIds.size > 0)
        ? effectiveClusteredIds
        : null;
  const splitFilteredIdsKey = sortedSetKey(splitFilteredReadIds);
  const activeScopeSets = [
    overrideFilteredIds,
    splitFilteredReadIds,
    hasFilter ? (myFilteredReadIds ?? null) : null,
    hasJupyterFilter ? (jupyterFilterSet ?? null) : null,
    clusterScopeSet,
  ].filter((s): s is Set<string> => s != null);
  // Round 24 M2: intersect restrictions expressed exclusively in the qualified alignment-record
  // namespace before sampling; for genuinely mixed namespaces, pass all representable groups so
  // the server evaluates membership against complete row identities before applying max_working_reads.
  const qualifiedOnlySets = activeScopeSets.filter(isPureQualifiedSet);
  const otherScopeSets = activeScopeSets.filter(s => !isPureQualifiedSet(s));
  const { effectiveScopeSets, emptyQualifiedIntersection, intersectedPureQualified } = useMemo(() => {
    if (qualifiedOnlySets.length > 1) {
      const ordered = [...qualifiedOnlySets].sort((a, b) => a.size - b.size);
      const [smallest, ...rest] = ordered;
      const inter = new Set<string>();
      for (const id of smallest) {
        if (rest.every(s => s.has(id))) inter.add(id);
      }
      if (inter.size === 0) {
        return { effectiveScopeSets: [] as Set<string>[], emptyQualifiedIntersection: true, intersectedPureQualified: null as Set<string> | null };
      }
      return {
        effectiveScopeSets: [inter, ...otherScopeSets],
        emptyQualifiedIntersection: false,
        intersectedPureQualified: otherScopeSets.length === 0 ? inter : null,
      };
    }
    return { effectiveScopeSets: activeScopeSets, emptyQualifiedIntersection: false, intersectedPureQualified: null as Set<string> | null };
  }, [clusterScopeSet, overrideFilteredIdsKey, overrideFilteredIds, splitFilteredIdsKey, splitFilteredReadIds, hasFilter, myFilteredReadIds, hasJupyterFilter, jupyterFilterSet]);

  const hasMixedOpaqueScope = !emptyQualifiedIntersection
    && effectiveScopeSets.length > 1
    && effectiveScopeSets.some(s => hasOpaqueQualifiedId(s));
  // Multiple ordinary restrictions where at least one carries numeric-suffix aliases (e.g. panel r_1
  // and notebook r_1_2): normalizing and intersecting in base space empties the query, losing display
  // reads under Low-memory caps; route through separate conjunctive filter_groups instead (Round 32 M6).
  const hasMultiOrdinarySuffixScope = !emptyQualifiedIntersection
    && effectiveScopeSets.length > 1
    && effectiveScopeSets.some(s => hasNumericSuffixQnames(s));
  // Numeric-suffix focus/branch IDs (e.g. read_0014, or {r_1, z} alongside r) strip to a shared base
  // in normalizeRequestReadIds, allowing Low-memory working-set caps to fill with sibling aliases.
  // Preserve exact focused/branched identities with exact_filter_ids=true (Round 23 M3 / Round 24 M1).
  const numericSuffixFocusNeedsFullPool = hasNumericSuffixQnames(rootClusterFocusReadIds)
    || (Boolean(branchReadScopeActive) && hasNumericSuffixQnames(branchReadIds));
  const nonClusterFilterSets = [
    overrideFilteredIds,
    splitFilteredReadIds,
    hasFilter ? (myFilteredReadIds ?? null) : null,
    hasJupyterFilter ? (jupyterFilterSet ?? null) : null,
  ].filter((s): s is Set<string> => s != null);
  // Explicit native fitted (savedFitActive), focused, or branched cluster cohort:
  // apply ordinary non-cluster filter alias semantics to the explicit cluster membership first,
  // then request surviving exact cluster identities with exact_filter_ids=true so redundant filters
  // never re-enable base-alias displacement (Round 25 M1 / Round 26 M2).
  const explicitNativeClusterScope = Boolean(
    !emptyQualifiedIntersection
    && !savedFitLossyIds
    && !hasMixedOpaqueScope
    && clusterScopeSet != null
    && clusterScopeSet.size > 0
    && clusterScopeSet.size <= MAX_REGISTERED_FILTER_IDS
    && !hasExactLiftedIds(clusterScopeSet)
    && (savedFitActive || hasClusterFocus || Boolean(branchReadScopeActive))
    && nonClusterFilterSets.every(s => s.size <= MAX_REGISTERED_FILTER_IDS && !hasExactLiftedIds(s)),
  );
  const { survivingClusterIds, emptyClusterFilterIntersection } = useMemo(() => {
    if (!explicitNativeClusterScope || !clusterScopeSet) {
      return { survivingClusterIds: null as Set<string> | null, emptyClusterFilterIntersection: false };
    }
    if (nonClusterFilterSets.length === 0) {
      return { survivingClusterIds: clusterScopeSet, emptyClusterFilterIntersection: false };
    }
    if (nonClusterFilterSets.some(s => s.size === 0)) {
      return { survivingClusterIds: null as Set<string> | null, emptyClusterFilterIntersection: true };
    }
    // Single-level non-sibling ordinary matching (Round 34 H5).
    const compiledFilters = nonClusterFilterSets.map(s => {
      const exactSet = new Set<string>();
      const aliasSet = new Set<string>();
      for (const raw of s) {
        const text = String(raw);
        if (!text) continue;
        exactSet.add(text);
        if (!text.startsWith('alignment-record:') && !text.startsWith('lift-cohort:v1 ') && !text.startsWith('lift-record:v1 ')) {
          aliasSet.add(text.replace(/_\d+$/, ''));
        }
      }
      return { exactSet, aliasSet };
    });
    const surviving = new Set<string>();
    for (const cid of clusterScopeSet) {
      const text = String(cid);
      const isQual = text.startsWith('alignment-record:') || text.startsWith('lift-cohort:v1 ') || text.startsWith('lift-record:v1 ');
      const base = isQual ? text : text.replace(/_\d+$/, '');
      if (compiledFilters.every(({ exactSet, aliasSet }) => exactSet.has(text) || (!isQual && (aliasSet.has(text) || exactSet.has(base))))) {
        surviving.add(text);
      }
    }
    return surviving.size > 0
      ? { survivingClusterIds: surviving, emptyClusterFilterIntersection: false }
      : { survivingClusterIds: null as Set<string> | null, emptyClusterFilterIntersection: true };
  }, [explicitNativeClusterScope, clusterScopeSet, overrideFilteredIdsKey, overrideFilteredIds, splitFilteredIdsKey, splitFilteredReadIds, hasFilter, myFilteredReadIds, hasJupyterFilter, jupyterFilterSet]);
  const mixedFilterGroups = useMemo(() => {
    if (
      unfilteredDynamic
      || savedFitLossyIds
      || emptyQualifiedIntersection
      || explicitNativeClusterScope
      || !(hasMixedOpaqueScope || hasMultiOrdinarySuffixScope)
    ) return null;
    // Preserve original unexpanded identifiers in every conjunctive group so backend single-level
    // non-sibling matching never cross-matches siblings (Round 34 H5).
    const rep = effectiveScopeSets
      .filter(s => s.size > 0 && s.size <= MAX_REGISTERED_FILTER_IDS && !hasExactLiftedIds(s))
      .map(s => {
        const ids = Array.from(s, v => String(v)).filter(Boolean).sort();
        return { ids, key: idsKey(ids) };
      });
    return rep.length > 1 ? rep : null;
  }, [unfilteredDynamic, savedFitLossyIds, emptyQualifiedIntersection, explicitNativeClusterScope, hasMixedOpaqueScope, hasMultiOrdinarySuffixScope, effectiveScopeSets]);
  // Single ordinary restriction carrying numeric-suffix QNAMEs (e.g. panel filter `r_1_2`):
  // preserve the original identifiers with exact_filter_ids=false so the server performs
  // single-level alias matching (`r_1_2` -> `r_1`) instead of client+server double-stripping to `r` (Round 33 M3).
  const singleOrdinarySuffixSet = !emptyQualifiedIntersection
    && !emptyClusterFilterIntersection
    && !explicitNativeClusterScope
    && !hasMixedOpaqueScope
    && !intersectedPureQualified
    && effectiveScopeSets.length === 1
    && effectiveScopeSets[0].size > 0
    && effectiveScopeSets[0].size <= MAX_REGISTERED_FILTER_IDS
    && !hasExactLiftedIds(effectiveScopeSets[0])
    && hasNumericSuffixQnames(effectiveScopeSets[0])
    ? effectiveScopeSets[0]
    : null;
  const singleScopeSafeSuperset = useMemo(() => {
    if (emptyQualifiedIntersection || emptyClusterFilterIntersection || mixedFilterGroups || explicitNativeClusterScope) return null;
    if (intersectedPureQualified) return intersectedPureQualified;
    if (!(hasMixedOpaqueScope || numericSuffixFocusNeedsFullPool)) return null;
    const candidates = effectiveScopeSets.filter(
      s => s.size > 0 && s.size <= MAX_REGISTERED_FILTER_IDS && !hasExactLiftedIds(s),
    );
    if (candidates.length === 0) return null;
    candidates.sort((a, b) => a.size - b.size);
    return candidates[0];
  }, [emptyQualifiedIntersection, emptyClusterFilterIntersection, mixedFilterGroups, explicitNativeClusterScope, intersectedPureQualified, hasMixedOpaqueScope, numericSuffixFocusNeedsFullPool, effectiveScopeSets]);

  const jupyterFilterKey = sortedSetKey(jupyterFilterSet);
  const NO_READS_SENTINEL = '\u0000no-reads';
  // Raw read IDs: requestFilterParamFromSets strips the segment suffix itself,
  // exactly once (stripping twice turns a_1_2 into a, which the server misses).
  const requestFilterIdsParam = useMemo(() => {
    if (emptyQualifiedIntersection || emptyClusterFilterIntersection) return NO_READS_SENTINEL;
    if (unfilteredDynamic || savedFitLossyIds || mixedFilterGroups) return '';
    if (intersectedPureQualified) {
      return exactRequestFilterParam(intersectedPureQualified);
    }
    if (explicitNativeClusterScope && survivingClusterIds) {
      return exactRequestFilterParam(survivingClusterIds);
    }
    if (singleOrdinarySuffixSet) {
      return exactRequestFilterParam(singleOrdinarySuffixSet);
    }
    if (hasMixedOpaqueScope || numericSuffixFocusNeedsFullPool) {
      if (!singleScopeSafeSuperset) return '';
      return hasNumericSuffixQnames(singleScopeSafeSuperset)
        ? exactRequestFilterParam(singleScopeSafeSuperset)
        : requestFilterParamFromSets(singleScopeSafeSuperset);
    }
    return requestFilterParamFromSets(
      overrideFilteredIds,
      splitFilteredReadIds,
      branchReadScopeActive ? branchReadIds ?? new Set<string>() : null,
      hasFilter ? myFilteredReadIds ?? null : null,
      hasJupyterFilter ? jupyterFilterSet ?? null : null,
      rootClusterFocusReadIds,
      effectiveClusteredIds,
    );
  }, [emptyQualifiedIntersection, emptyClusterFilterIntersection, unfilteredDynamic, savedFitLossyIds, mixedFilterGroups, intersectedPureQualified, explicitNativeClusterScope, survivingClusterIds, singleOrdinarySuffixSet, hasMixedOpaqueScope, numericSuffixFocusNeedsFullPool, singleScopeSafeSuperset, overrideFilteredIdsKey, overrideFilteredIds, splitFilteredIdsKey, splitFilteredReadIds, branchReadIdsKey, branchReadScopeActive, branchReadIds, hasFilter, myFilteredReadIds, hasJupyterFilter, jupyterFilterKey, jupyterFilterSet, rootClusterFocusReadIdsKey, rootClusterFocusReadIds, clusteredReadIdsKey, effectiveClusteredIds]);
  // A filter too large for filter_ids (a split panel's thousands of reads, or
  // large focused/branched/stable-clustered cohorts): a registered read set,
  // filter_set, so the server filters to the visible subset and returns only
  // max_reads display rows instead of streaming the entire uncapped cohort.
  // Skip filter_set and capping whenever a cluster/focus/branch cohort carries
  // placement-specific live-lift IDs whose normalization to bare QNAMEs could
  // let sibling placements consume max_reads before exact client filtering.
  const clusterRefill = useBrowserStore(s => s.clusterRefill);
  const liftFocusLosesIdentity = hasExactLiftedIds(rootClusterFocusReadIds);
  const liftBranchLosesIdentity = Boolean(branchReadScopeActive) && hasExactLiftedIds(branchReadIds);
  const liftClusterLosesIdentity = (!unfilteredDynamic && hasExactLiftedIds(effectiveClusteredIds)) || savedFitLossyIds;
  const liftFilterLosesIdentity = (hasFilter && hasExactLiftedIds(myFilteredReadIds))
    || hasExactLiftedIds(splitFilteredReadIds)
    || hasExactLiftedIds(overrideFilteredIds)
    || (hasJupyterFilter && hasExactLiftedIds(jupyterFilterSet));
  const liftedCohortNeedsFullPool = liftFocusLosesIdentity
    || liftBranchLosesIdentity
    || liftClusterLosesIdentity
    || liftFilterLosesIdentity
    || hasMixedOpaqueScope
    || numericSuffixFocusNeedsFullPool;
  const focusedClusterCohort = (hasClusterFocus && !branchReadScopeActive && !!rootClusterFocusReadIds?.size && !liftFocusLosesIdentity)
    || (Boolean(branchReadScopeActive) && !!branchReadIds?.size && !liftBranchLosesIdentity)
    || (clusterRefill && hasClusterFocus && !branchReadScopeActive && !!rootClusterFocusReadIds?.size && !liftFocusLosesIdentity);
  const stableUnfocusedClusterCohort = !hasOtherScopeFilter
    && (!panelDynamicallyReassigned || savedFitActive)
    && Boolean(effectiveClusteredIds && effectiveClusteredIds.size > 0)
    && !liftClusterLosesIdentity;
  const largeFilterIds = useMemo(() => {
    if (requestFilterIdsParam || mixedFilterGroups) return null;
    if (intersectedPureQualified) {
      return exactLargeFilterIds(intersectedPureQualified);
    }
    if (explicitNativeClusterScope && survivingClusterIds) {
      return exactLargeFilterIds(survivingClusterIds);
    }
    if (singleOrdinarySuffixSet) {
      return exactLargeFilterIds(singleOrdinarySuffixSet);
    }
    if (hasMixedOpaqueScope || numericSuffixFocusNeedsFullPool) {
      if (!singleScopeSafeSuperset) return null;
      return hasNumericSuffixQnames(singleScopeSafeSuperset)
        ? exactLargeFilterIds(singleScopeSafeSuperset)
        : largeRequestFilterIds(singleScopeSafeSuperset);
    }
    if (!(hasFilter || hasJupyterFilter || splitFilteredReadIds != null || focusedClusterCohort || stableUnfocusedClusterCohort)) return null;
    return largeRequestFilterIds(
      overrideFilteredIds,
      splitFilteredReadIds,
      branchReadScopeActive ? branchReadIds ?? new Set<string>() : null,
      hasFilter ? myFilteredReadIds ?? null : null,
      hasJupyterFilter ? jupyterFilterSet ?? null : null,
      rootClusterFocusReadIds,
      effectiveClusteredIds,
    );
  }, [requestFilterIdsParam, mixedFilterGroups, intersectedPureQualified, explicitNativeClusterScope, survivingClusterIds, singleOrdinarySuffixSet, hasMixedOpaqueScope, numericSuffixFocusNeedsFullPool, singleScopeSafeSuperset, hasFilter, hasJupyterFilter, jupyterFilterKey, jupyterFilterSet, splitFilteredReadIds, splitFilteredIdsKey, focusedClusterCohort, stableUnfocusedClusterCohort, overrideFilteredIdsKey, overrideFilteredIds, branchReadIdsKey, branchReadScopeActive, branchReadIds, myFilteredReadIds,
    rootClusterFocusReadIdsKey, rootClusterFocusReadIds, clusteredReadIdsKey, effectiveClusteredIds]);
  const useExactFilterIds = Boolean(
    !mixedFilterGroups
    && !emptyClusterFilterIntersection
    && (requestFilterIdsParam || largeFilterIds)
    && (
      Boolean(intersectedPureQualified)
      || (explicitNativeClusterScope && Boolean(survivingClusterIds))
      || (numericSuffixFocusNeedsFullPool && singleScopeSafeSuperset === clusterScopeSet)
    ),
  );
  const mixedFilterGroupsKey = useMemo(
    () => (mixedFilterGroups ? mixedFilterGroups.map(g => g.key).join('|') : ''),
    [mixedFilterGroups],
  );
  const largeFilterKey = useMemo(() => (largeFilterIds ? idsKey(largeFilterIds) : ''), [largeFilterIds]);
  const requestFilterKey = requestFilterIdsParam
    || (mixedFilterGroupsKey ? `groups:${mixedFilterGroupsKey}` : '')
    || (largeFilterKey ? `set:${largeFilterKey}` : '');
  // If a standalone read filter exceeds MAX_REGISTERED_FILTER_IDS (500k) so neither
  // filter_ids nor filter_set could be sent, fetch the uncapped pool so client-side
  // filtering does not lose matching reads to a premature server cap.
  const oversizedFilterNeedsFullPool = !requestFilterKey && Boolean(
    (hasFilter && myFilteredReadIds && myFilteredReadIds.size > MAX_REGISTERED_FILTER_IDS)
    || (hasJupyterFilter && jupyterFilterSet && jupyterFilterSet.size > MAX_REGISTERED_FILTER_IDS)
    || (overrideFilteredIds && overrideFilteredIds.size > MAX_REGISTERED_FILTER_IDS),
  );

  useEffect(() => () => cancelReadPrefetch(datasetId), [datasetId, refreshGeneration]);

  // Fetch active reads from server
  useEffect(() => {
    if (!activeRef.current) { skippedReadsRef.current = true; return; }
    const controller = new AbortController();
    const cancelled = () => controller.signal.aborted;

    const thisSequence = ++fetchSequenceRef.current;
    // The read policy this fetch is sent under (Codex r4 H5); its key once the server is known to have used it.
    const thisPolicy = fetchReadPolicy();
    if (DEBUG) console.log(`[FETCH ${datasetId}] Effect triggered: seq=${thisSequence}, viewport=${start}-${end}, currentDataSeq=${currentDataSequenceRef.current}`);

    let firstPaintShown = false;
    const fetchReads = async () => {
      if (!chrom || end <= start) {
        if (DEBUG) console.log(`[FETCH ${datasetId}] Skipping - invalid viewport`);
        lastCompletedRequestRef.current = null;
        shownViewKeyRef.current = null;
        setDataViewportKey('');
        setServerMetaprofile(null);
        setSvSummary(null);
        setFirstPaint(null);
        setFulfilledReadFetchCount(0);
        setFetchFailed(false);
        setFetchError(null);
        setFullSetFailed(false);
        setWarning(null);
        // A fetch this one superseded (aborted) never clears its loading flag.
        setLoading(false);
        return;
      }

      const requestViewportKey = makeDataViewportKey(chrom, start, end, datasetId, linkedSessionId, linkedRegion, readStrand, liftHap);
      const regionWidth = end - start;
      if (regionWidth > maxRegionForReads && !linkedSessionId) {
        shownViewKeyRef.current = null;
        partialRequestKeyRef.current = null;   // its first paint is no longer drawn: coming back loads it again
        setReads([]);
        setTotalReads(0);
        setTotalOverlappingReads(0);
        setTotalSpanningReads(0);
        setWorkingReads(0);
        setInScopeBeforeFilters(null);
        setHiddenByMinFootprints(0);
        setDataViewportKey(requestViewportKey);
        setServerMetaprofile(null);
        setSvSummary(null);
        setFirstPaint(null);
        setFulfilledReadFetchCount(0);
        setFetchFailed(false);
        setFetchError(null);
        setFullSetFailed(false);
        setWarning(null);
        currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = thisPolicy;
        setDataSequence(thisSequence);
        lastCompletedRequestRef.current = null;
        setLoading(false);
        return;
      }

      if (hasPushedReads && jupyterPushedReads) {
        partialRequestKeyRef.current = null;
        setReads(jupyterPushedReads as CompactRead[]);
        setTotalReads(jupyterPushedReads.length);
        setTotalOverlappingReads(jupyterPushedReads.length);
        setTotalSpanningReads(jupyterPushedReads.length);
        setWorkingReads(jupyterPushedReads.length);
        setInScopeBeforeFilters(null);
        setHiddenByMinFootprints(0);
        setHasMethylationData(false);
        setDataViewportKey(requestViewportKey);
        setServerMetaprofile(null);
        setSvSummary(null);
        setFirstPaint(null);
        setFulfilledReadFetchCount(Number.MAX_SAFE_INTEGER);
        setFetchFailed(false);
        setFetchError(null);
        setFullSetFailed(false);
        setWarning(null);
        // Pushed rows were not answered under a known read policy (Codex r5 H5).
        currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = undefined;
        setDataSequence(thisSequence);
        lastCompletedRequestRef.current = null;
        setLoading(false);
        return;
      }

      setLoading(true);
      setFetchFailed(false);
      setFetchError(null);
      setFullSetFailed(false);
      if (DEBUG) console.log(`[FETCH ${datasetId}] Starting fetch: seq=${thisSequence}, loading=true`);

      // A focused or branched cluster cohort larger than the safe query-string
      // ID cap falls back to an uncapped pool only if filter_set was not used
      // (e.g. placement-specific lifted IDs). Unfocused dynamic-clustering
      // panels stay capped once the cohort exceeds cappedFetchLimit so panning
      // does not serialize 50k+ rows only for finalize() to slice them down.
      const fetchFullClusterPool = liftedCohortNeedsFullPool || oversizedFilterNeedsFullPool || clusterCohortNeedsFullPool(
        resolveClusterPoolScope(
          rootClusterFocusRequestIds ?? (branchReadScopeActive ? branchReadIds : null),
          Boolean(branchReadScopeActive),
          clusteredRequestIds,
          cappedFetchLimit,
          panelDynamicallyReassigned,
        ),
        requestFilterKey,
      );
      const maxReads = fetchFullClusterPool ? 0 : cappedFetchLimit;
      const serverProfileMaxReads = backgroundReadCap == null ? 0 : profileCap;
      const fulfilledRequestCount = maxReads <= 0 ? Number.MAX_SAFE_INTEGER : maxReads;

      try {
        let data: ReadsResponse;
        let completedRequestKey: string | null = null;
        let requestKind: 'single' | 'batch' | 'linked' = 'single';
        let singleParams: URLSearchParams | null = null;   // the single request's (a deferred SV summary follows it)
        let requestMs: number | null = null;
        let batchServerMs: number | undefined;
        // A partial first paint (services/first_paint.py) is applied like a response, then the full set replaces it.
        let partialReadIds: string | null = null;
        const applyReadsData = async (data: ReadsResponse, partial: boolean) => {
          if (requestMs !== null) {
            const datasetServerMs = data.server_elapsed_ms;
            const serverMs = requestKind === 'batch'
              ? (batchServerMs ?? datasetServerMs)
              : datasetServerMs;
            const clientOverheadMs = typeof serverMs === 'number'
              ? Math.max(0, requestMs - serverMs)
              : undefined;
            logPerfTiming('read.fetch', requestMs, {
              kind: partial ? `${requestKind}-first-paint` : requestKind,
              datasetId,
              region: `${chrom}:${start}-${end}`,
              reads: data.reads?.length ?? 0,
              display: data.display_count ?? data.count ?? 0,
              working: data.working_count,
              inScope: data.total_in_scope ?? data.total,
              spanning: data.total_spanning,
              serverMs,
              serverTimings: data.server_timings,
              datasetServerMs: requestKind === 'batch' ? datasetServerMs : undefined,
              clientOverheadMs: clientOverheadMs === undefined ? undefined : Math.round(clientOverheadMs * 10) / 10,
              layers: requestedLayers,
              layerQualities: needsLayerQualities,
              methylation: needsMethylation,
              cigar: needsCigar,
              spanningOnly,
            }, 75);
          }
          if (DEBUG) console.log(`[FETCH ${datasetId}] Data arrived: seq=${thisSequence}, reads=${(data.reads || []).length}, fetchSeq=${fetchSequenceRef.current}`);
          let nextReads = hydrateDerivedReadLayers(data.reads || []);
          if (isBAM && insertionIds && useBrowserStore.getState().datasets.find(d => d.id === datasetId)?.data_type === 'bam') {
            const current = useBrowserStore.getState();
            const panel = current.panels.find(p => p.datasetId === datasetId && (p.stateKey ?? p.datasetId) === (stateKey ?? datasetId));
            const columns = (current.liveLiftExpansions?.[liveLiftViewKey(panel)] ?? []).filter(c => (c.source === 'reads' && c.datasetId === datasetId || c.associate_native) && c.chrom === chrom);
            try {
              nextReads = await enrichNativeRows(nextReads, { dataset_id: datasetId, chrom, start: Math.floor(start), end: Math.ceil(end) },
                columns, requestedLayers, showDuplicateReads, controller.signal, {min_fp_quality:minFpQuality,infer_legacy_layers:legacyLayerInference,legacy_nuc_min_size:legacyNucMinSize});
            } catch (error) { if (controller.signal.aborted) return; console.warn('Alternate block enrichment unavailable', error); }
            if (controller.signal.aborted || fetchSequenceRef.current !== thisSequence) return;
          }
          const nextDisplayCount = data.display_count ?? data.count ?? nextReads.length;
          const nextWorkingCount = data.working_count ?? nextDisplayCount;
          const nextInScopeCount = data.total_in_scope ?? data.total ?? nextWorkingCount;
          const nextOverlappingCount = data.total_overlapping ?? nextInScopeCount;
          // A first paint drew these reads already (the full set draws the same ones): keep its rows.
          const nextIds = nextReads.map(read => read.id).join('\n');
          if (partial) partialReadIds = nextIds;
          if (partial || nextIds !== partialReadIds) setReads(nextReads);
          // A first paint replaces the rows: the completed request is no longer what is shown (Codex r6 H5).
          if (partial) lastCompletedRequestRef.current = null;
          shownViewKeyRef.current = requestViewportKey;
          setFirstPaint(partial ? (data.first_paint ?? null) : null);
          if (!partial) partialRequestKeyRef.current = null;
          setTotalReads(nextInScopeCount);
          setTotalOverlappingReads(nextOverlappingCount);
          setTotalSpanningReads(data.total_spanning ?? nextWorkingCount);
          setWorkingReads(nextWorkingCount);
          setHiddenByMinFootprints(typeof data.hidden_by_min_footprints === 'number' ? data.hidden_by_min_footprints : 0);
          setWorkingSampling(data.working_sampling ?? null);
          setInScopeBeforeFilters(!partial && !data.working_sampling && typeof data.signal_counts?.kept === 'number'
            ? data.signal_counts.kept : null);
          useBrowserStore.getState().setSignalCounts(stateKey ?? datasetId, data.signal_counts
            ? { datasetId, locus: requestViewportKey, counts: data.signal_counts } : null);
          setHasMethylationData(data.has_methylation || false);
          setDataViewportKey(requestViewportKey);
          setServerMetaprofile(data.metaprofile ?? null);
          setSvSummary(data.sv_summary ?? null);
          setDeferredSv(null);   // a newer response: an older follow-up is abandoned (set again below if this defers)
          // Generic layer auto-detection: any layer name in the response gets
          // an enabledModTypes entry + is stamped onto the dataset so the UI
          // can gate toggles on actual data presence. Supports arbitrary custom
          // annotation types from the fiberseq MA spec.
          // Default-on for primary segmentation layers: nuc + TF. Secondary
          // layers (FIRE/accessibility, deam, methylation, arbitrary custom
          // types) remain opt-in to keep navigation lean and the display calm.
          const layers = data.available_layers;
          if (layers && Array.isArray(layers) && layers.length > 0) {
            const store = useBrowserStore.getState();
            const current = store.enabledModTypes;
            // Auto-enable newly-discovered primary layers only.
            const newlyDiscovered = layers.filter(n => {
              const key = normalizeAnnotationLayer(n) ?? n;
              return !(key in current);
            });
            if (newlyDiscovered.length > 0) {
              newlyDiscovered.forEach(layerName => {
                const key = normalizeAnnotationLayer(layerName) ?? layerName;
                const defaultOn = discoveredLayerDefault(key);
                if (defaultOn === null) return;
                if (defaultOn || !(key in current)) {
                  store.toggleModType(layerName as any, defaultOn);
                }
              });
            }
            // Always stamp discovered layers onto this dataset so ViewSection
            // can filter toggles by dataset presence. Runs every fetch because
            // different viewports can expose different layers; merges, never replaces.
            store.mergeDatasetAvailableLayers(datasetId, layers);
          }
          if (data.warning) {
            setWarning(data.warning);
            console.warn(`[${datasetId}] Server warning: ${data.warning}`);
          } else {
            setWarning(null);
          }
          if (completedRequestKey && !partial) {
            lastCompletedRequestRef.current = { key: completedRequestKey, refreshGeneration, policy: thisPolicy };
          }
          setFulfilledReadFetchCount(fulfilledRequestCount);
          currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = thisPolicy;
          setDataSequence(thisSequence);
          if (DEBUG) console.log(`[FETCH ${datasetId}] Data sequence set: currentDataSeq=${thisSequence}`);
        };

        if (linkedSessionId && linkedRegion) {
          requestKind = 'linked';
          if (DEBUG) console.log(`[${panelLabel}] Fetching LINKED reads: session=${linkedSessionId}, region=${linkedRegion}, sortBy=${linkedSortBy || 'x'}`);

          const fetchParams = new URLSearchParams({
            session_id: linkedSessionId,
            region: linkedRegion,
            max_reads: maxReads.toString(),
            sort_by: linkedSortBy || 'x',
            hide_terminal_gaps: hideTerminalGaps.toString(),
            terminal_gap_threshold: terminalGapThreshold.toString(),
            infer_legacy_layers: legacyLayerInference.toString(),
            legacy_nuc_min_size: legacyNucMinSize.toString(),
            include_duplicates: showDuplicateReads.toString(),
            include_qcfail: showQcFailReads.toString(),
            hide_uncalled: hideUncalledReads.toString(),
            sample_seed: sampleSeed,
            read_end_footprints: readEndFootprints,
          });
          if (pinnedKey) fetchParams.set('pin_ids', pinnedKey);
          const requestKey = linkedCompactReadsQueryKey(fetchParams);
          const lastCompleted = lastCompletedRequestRef.current;
          if (lastCompleted?.key === requestKey && lastCompleted.refreshGeneration === refreshGeneration) {
            // Session-relative reads stay valid across pans within the session's
            // bounds: mark them current for this viewport, or the track treats
            // them as stale and never redraws.
            setDataViewportKey(requestViewportKey);
            currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = lastCompleted.policy;
            setDataSequence(thisSequence);
            setLoading(false);
            return;
          }

          const requestStarted = nowMs();
          data = await getLinkedCompactReads<ReadsResponse>(fetchParams, { signal: controller.signal, activity: READ_TRACK_ACTIVITY });
          requestMs = nowMs() - requestStarted;
          completedRequestKey = requestKey;

          if (!cancelled()) {
            if (DEBUG) console.log(`[${panelLabel}] Received ${data.reads?.length || 0} LINKED reads (paired with other panel)`);
          }
        } else {
          const fetchParams = new URLSearchParams({
            chrom,
            start: start.toString(),
            end: end.toString(),
            viewport_start: start.toString(),
            viewport_end: end.toString(),
            max_reads: maxReads.toString(),
            spanning: spanningOnly.toString(),
            dataset_id: datasetId,
            include_methylation: needsMethylation.toString(),
            include_layers: needsLayers.toString(),
            include_layer_qualities: needsLayerQualities.toString(),
            include_cigar: needsCigar.toString(),
            include_mismatches: needsMismatches.toString(),
            include_duplicates: showDuplicateReads.toString(),
            include_qcfail: showQcFailReads.toString(),
            hide_uncalled: hideUncalledReads.toString(),
            ml_threshold: '125',
            hide_terminal_gaps: hideTerminalGaps.toString(),
            terminal_gap_threshold: terminalGapThreshold.toString(),
            infer_legacy_layers: legacyLayerInference.toString(),
            legacy_nuc_min_size: legacyNucMinSize.toString(),
            sample_seed: sampleSeed,
            read_end_footprints: readEndFootprints,
            min_sv_len: String(minSvLen),
            sv_conflict_options: conflictOptionsKey,
            include_sv_summary: String(svSummaryEnabled),
          });
          if (svHiddenKey) fetchParams.set('sv_hidden_reads', svHiddenKey);
          fetchParams.set('refresh_generation', String(refreshGeneration));
          const source = useBrowserStore.getState().datasets.find(d => d.id === datasetId);
          fetchParams.set('source_identity', JSON.stringify(source ? readRowsIdentity(source, carriesRegularityLayer(requestedLayers)
            || (needsLayers && requestedLayers.length === 0)) : datasetId));
          const wantsFullWorkingSet = loadAllReads || readDisplayMode === 'all';
          if (wantsFullWorkingSet) fetchParams.set('full_working_set', 'true');
          if (requestedLayersKey) {
            fetchParams.set('layer_names', requestedLayersKey.split(SET_KEY_SEPARATOR).join(','));
          }
          if (useServerMetaprofile && !mixedFilterGroups && !hasMixedOpaqueScope && !emptyQualifiedIntersection) {
            fetchParams.set('include_metaprofile', 'true');
            fetchParams.set('profile_max_reads', serverProfileMaxReads.toString());
            if (serverMetaprofileLayersKey) {
              fetchParams.set('metaprofile_layers', serverMetaprofileLayersKey.split(SET_KEY_SEPARATOR).join(','));
            }
          }

          if (panelLabel) {
            if (DEBUG) console.log(`[${panelLabel}] Fetching reads: ${chrom}:${start}-${end}, spanning=${spanningOnly}, filter=${overrideFilteredIds?.size || 0} IDs`);
          } else {
            if (DEBUG) console.log(`[Regular view] Fetching: ${chrom}:${start}-${end}, spanning=${spanningOnly}`);
          }

          if (isBAM && minFpQuality > 0) {
            fetchParams.set('min_fp_quality', minFpQuality.toString());
          }

          if (minFootprints > 0) {
            fetchParams.set('min_footprints', minFootprints.toString());
          }

          if (fillSmallGaps && fillGapSize > 0) {
            fetchParams.set('fill_gap_size', fillGapSize.toString());
          }

          // NOTE: cluster_focus (cluster numbers) is intentionally NOT sent. The
          // backend resolves it against its single most-recent assignment map,
          // which is wrong once a cluster tree exists. Instead the frontend
          // resolves the visible read IDs from the active node and sends them as
          // filter_ids (see branchReadIds in ReadTrack).
          const registerFilterSetParam = async (fresh = false): Promise<string | null> => {
            if (mixedFilterGroups && mixedFilterGroups.length > 0) {
              const registered = await Promise.all(
                mixedFilterGroups.map(g => registerReadSet(g.ids, g.key, fresh)),
              );
              return registered.join(',');
            }
            if (largeFilterIds) {
              return registerReadSet(largeFilterIds, largeFilterKey, fresh);
            }
            return null;
          };
          if (requestFilterIdsParam) {
            fetchParams.set('filter_ids', requestFilterIdsParam);
          } else if (mixedFilterGroups || largeFilterIds) {
            const setParam = await registerFilterSetParam(false);
            if (cancelled()) return;
            if (setParam) fetchParams.set('filter_set', setParam);
          }
          if (useExactFilterIds) {
            fetchParams.set('exact_filter_ids', 'true');
          }
          // A large named load (a cluster refill's visible clusters) draws its reads first; the SV band follows.
          if (svSummaryEnabled && (requestFilterIdsParam || largeFilterIds || mixedFilterGroups)) fetchParams.set('defer_sv_summary', 'true');
          // A read gone to by name stays in the server's display sample.
          if (pinnedKey) {
            fetchParams.set('pin_ids', pinnedKey);
          }
          if (readStrand) {
            fetchParams.set('strand', readStrand);
            fetchParams.set('include_methylation', 'true');
          }
          if (liftHap) fetchParams.set('lift_hap', liftHap);
          if (insertionIds) fetchParams.set('insertion_ids', insertionIds);
          if (stateKey) fetchParams.set('panel_key', stateKey);

          // A one-strand panel filters on the server per request, which the
          // combined multi-dataset request doesn't do.
          // compact_all serves SV events at the cache floor only (50 bp).
          // (a panel with reads hidden from its SV summary asks on its own: the combined request has one summary per dataset)
          const canBatchDatasets = !svHiddenKey && !readStrand && !liftHap && !insertionIds && showsMainView && minSvLen >= SV_MIN_LEN_DEFAULT && canBatchReadDatasets(
            batchDatasetIds.split(',').filter(Boolean).length,
            needsCigar,
            requestFilterKey,
            clusteredRequestIds,
            // Independent dense loads can stream and retain each cohort for navigation.
            getBrowserPerformanceProfile().tier === 'high' && displayFetchCap >= 2000,
          );
          // A panel the combined request would load whole, but for a cohort (a cluster run, a read filter): it loads
          // the same read set on its own, every read in view, never a deep-view sample. A cluster or a hub filter
          // never switches the panel from all reads to a sample with other totals; the full set is the broad cache
          // the combined request filled.
          const wholeExceptCohort = !canBatchDatasets && !loadAllReads && !readStrand && !liftHap && !insertionIds && showsMainView
            && minSvLen >= SV_MIN_LEN_DEFAULT && (Boolean(requestFilterKey) || (clusteredRequestIds?.size ?? 0) > 0)
            && getBrowserPerformanceProfile().tier !== 'low'
            && canBatchReadDatasets(batchDatasetIds.split(',').filter(Boolean).length, needsCigar, '', null,
              getBrowserPerformanceProfile().tier === 'high' && displayFetchCap >= 2000);
          if (wholeExceptCohort || oversizedFilterNeedsFullPool || liftedCohortNeedsFullPool) fetchParams.set('full_working_set', 'true');
          let batchParams: URLSearchParams | null = null;
          // In full view only the maximised panel loads: a new view's combined request would decode every dataset's
          // reads for panels that are hidden (they load theirs, once, when shown again). Read when the view changes,
          // not a dependency: entering or leaving full view alone never loads anything.
          const soloInFullView = fullViewHidesOthers(useBrowserStore.getState());
          if (canBatchDatasets && !soloInFullView) {
            batchParams = new URLSearchParams(fetchParams);
            batchParams.delete('dataset_id');
            batchParams.delete('panel_key');
            batchParams.set('dataset_ids', batchDatasetIds);
            // Every panel asks for the same group; its identity must match too.
            batchParams.set('source_identity', batchSourceIdentity);
            batchParams.set('include_sv_summary', String(batchNeedsSvSummary));
            batchParams.set('include_methylation', (batchNeedsMethylation ?? needsMethylation).toString());
            batchParams.set('include_layers', (batchRequestedLayersKey.length > 0 || (batchNeedsLayerQualities ?? false)).toString());
            batchParams.set('include_layer_qualities', (batchNeedsLayerQualities ?? needsLayerQualities).toString());
            if (batchRequestedLayersKey) {
              batchParams.set('layer_names', batchRequestedLayersKey.split(SET_KEY_SEPARATOR).join(','));
            } else {
              batchParams.delete('layer_names');
            }
            batchParams.set('include_metaprofile', 'false');
            batchParams.set('coverage_sample', (!spanningOnly).toString());
          }
          const requestKey = batchParams
            ? compactReadsAllQueryKey(batchParams)
            : compactReadsQueryKey(fetchParams);
          const lastCompleted = lastCompletedRequestRef.current;
          if (lastCompleted?.key === requestKey && lastCompleted.refreshGeneration === refreshGeneration) {
            currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = lastCompleted.policy;
            setDataSequence(thisSequence);
            setLoading(false);
            return;
          }

          if (batchParams) {
            requestKind = 'batch';
            const requestStarted = nowMs();
            // A cold deep view answers first with the reads drawn (services/first_paint.py). Exports and "Load all"
            // ask for every read at once, as before.
            // A re-run while this view's first paint is shown (the panel resized) asks for the full set only.
            // Only while that first paint is what the panel draws (a zoom-out or another view in between cleared it).
            const resumeFullSet = partialRequestKeyRef.current === requestKey && shownViewKeyRef.current === requestViewportKey;
            if (!resumeFullSet) partialRequestKeyRef.current = null;
            if (resumeFullSet) {
              // The first paint stays as it is (not loading again): only the rest of the view is awaited.
              firstPaintShown = true;
              setLoading(false);
              // The rows shown are this request's view: current for this run (the profile and other effects); their
              // policy is known once the full set arrives (Codex r5 H5).
              currentDataSequenceRef.current = thisSequence; dataPolicyRef.current = undefined;
              setDataSequence(thisSequence);
            }
            // The view drawn now asked again (a layer, cohort or setting changed, or the panel re-mounted with its rows
            // cached): its rows stay until the new ones arrive. A first paint is for a new locus only.
            const sameView = shownViewKeyRef.current === requestViewportKey;
            const firstPaintParams = resumeFullSet ? fullSetParams(batchParams) : new URLSearchParams(batchParams);
            if (!resumeFullSet && !sameView && !wantsFullWorkingSet && exportMatchedReadFetchCount == null && !useBrowserStore.getState().exportInProgress) {
              firstPaintParams.set('first_paint', 'true');
            }
            let batch = await getCompactReadsAll<CompactAllReadsResponse>(firstPaintParams, { signal: controller.signal, activity: READ_TRACK_ACTIVITY });
            if (isPartialReadsAll(batch)) {
              const partialData = batch.datasets?.[datasetId];
              if (partialData && !cancelled()) {
                requestMs = nowMs() - requestStarted;
                batchServerMs = batch.server_elapsed_ms;
                await applyReadsData(partialData, true);
                firstPaintShown = true;
                partialRequestKeyRef.current = requestKey;
                setLoading(false);
              }
              batch = await getCompactReadsAll<CompactAllReadsResponse>(fullSetParams(batchParams), { signal: controller.signal, activity: READ_TRACK_ACTIVITY });
            }
            requestMs = nowMs() - requestStarted;
            batchServerMs = batch.server_elapsed_ms;
            data = batch.datasets?.[datasetId] ?? {
              count: 0,
              total: 0,
              width: end - start,
              reads: [],
              dataset_id: datasetId,
              warning: `No reads returned for dataset ${datasetId}`,
            };
          } else {
            requestKind = 'single';
            singleParams = fetchParams;
            const requestStarted = nowMs();
            try {
              data = await getCompactReads<ReadsResponse>(fetchParams, {
                signal: controller.signal, activity: READ_TRACK_ACTIVITY,
                onReadProgress: partial => {
                  if (cancelled()) return;
                  const limit = Number(fetchParams.get('max_reads') || 0);
                  setReads(hydrateDerivedReadLayers(limit > 0 ? partial.reads.slice(0, limit) : partial.reads));
                  lastCompletedRequestRef.current = null;   // the rows are no longer the completed request's (Codex r5 H5)
                  setDataViewportKey(requestViewportKey);
                  setServerMetaprofile(null);
                  setSvSummary(null);
                },
              });
            } catch (error) {
              // A read set the server no longer holds (a restart, many panels): register it again, once.
              if (!(largeFilterIds || mixedFilterGroups) || cancelled()) throw error;
              const reRegistered = await registerFilterSetParam(true);
              if (cancelled() || !reRegistered) throw error;
              fetchParams.set('filter_set', reRegistered);
              data = await getCompactReads<ReadsResponse>(fetchParams, { signal: controller.signal, activity: READ_TRACK_ACTIVITY });
            }
            requestMs = nowMs() - requestStarted;
          }
          completedRequestKey = requestKey;

          if (!cancelled() && panelLabel) {
            if (DEBUG) console.log(`[${panelLabel}] Received: ${data.reads.length} reads (${data.total} total, ${data.total_spanning} spanning)`);
          }
        }

        if (!cancelled()) {
          await applyReadsData(data, false);
          if (data.sv_summary_deferred && requestKind === 'single' && singleParams && !cancelled()) {
            const ids = largeFilterIds, idsKeyVal = largeFilterKey, groups = mixedFilterGroups;
            setDeferredSv({
              params: new URLSearchParams(singleParams),
              key: data.sv_summary_key ?? null,
              // A read set the server dropped since (a restart): registered again, once, as the load does.
              reregister: (groups && groups.length > 0)
                ? async () => (await Promise.all(groups.map(g => registerReadSet(g.ids, g.key, true)))).join(',')
                : (ids ? async () => registerReadSet(ids, idsKeyVal, true) : null),
            });
          }
        } else {
          if (DEBUG) console.log(`[FETCH ${datasetId}] Data arrived but cancelled: seq=${thisSequence}`);
        }
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return;
        console.error('Failed to fetch reads:', err);
        if (!cancelled() && firstPaintShown) {
          // The full set failed after a first paint: the drawn reads stay (they are the view's),
          // and a nonblocking Retry control lets the user reload the full set.
          setFirstPaint(null);
          setFullSetFailed(true);
          setWarning('Could not load every read in this view: the reads drawn are shown; counts and the SV band are missing. Reload the region to try again.');
        } else if (!cancelled()) {
          // The track keeps no reads from the previous view (see ReadTrack): say why it's empty.
          shownViewKeyRef.current = null;
          setReads([]);
          lastCompletedRequestRef.current = null;   // nothing of the completed request is shown now (Codex r5 H5)
          const readableError = formatRequestError(err, 'Could not load reads for this region.');
          setWarning(readableError);
          setFetchError(readableError);
          setFetchFailed(true);
        }
      } finally {
        if (!cancelled()) {
          setLoading(false);
        }
      }
    };

    fetchReads();
    return () => { controller.abort(); };
  }, [stateKey, chrom, start, end, datasetId, needsMethylation, needsLayers, requestedLayersKey, needsLayerQualities, batchNeedsMethylation, batchRequestedLayersKey, batchNeedsLayerQualities, useServerMetaprofile, serverMetaprofileLayersKey, needsCigar, needsMismatches, fillSmallGaps, fillGapSize, hideTerminalGaps, terminalGapThreshold, legacyLayerInference, legacyNucMinSize, showDuplicateReads, showQcFailReads, hideUncalledReads, isBAM, minFpQuality, minFootprints, spanningOnly, readDisplayMode, downsampleCount, allReadsDisplayCap, backgroundReadCap, height, readRowHeight, readSeparatorMode, readSeparatorMinHeight, readSeparatorWidth, exportMatchedReadFetchCount, hasPushedReads, jupyterPushedReads, requestFilterIdsParam, requestFilterKey, useExactFilterIds, hasMixedOpaqueScope, emptyQualifiedIntersection, rootClusterFocusReadIdsKey, clusteredReadIdsKey, panelDynamicallyReassigned, liftedCohortNeedsFullPool, oversizedFilterNeedsFullPool, linkedSessionId, linkedRegion, linkedSortBy, panelLabel, refreshGeneration, maxRegionForReads, sampleSeed, batchDatasetIds, batchSourceIdentity, batchNeedsSvSummary, readStrand, liftHap, showsMainView, readEndFootprints, pinnedKey, minSvLen, svSummaryEnabled, conflictOptionsKey, svHiddenKey, loadAllReads, insertionIds, associationRevision, revealTick]);

  // The deferred SV summary (above): its own request, abandoned only when a newer response replaces it.
  useEffect(() => {
    if (!deferredSv) { setSvSummaryPending(false); return; }
    const controller = new AbortController();
    setSvSummaryPending(true);
    (async () => {
      const params = new URLSearchParams(deferredSv.params);
      let result;
      try {
        result = await getDeferredSvSummary(params, deferredSv.key, controller.signal);
      } catch (error) {
        if (controller.signal.aborted || !deferredSv.reregister) throw error;
        params.set('filter_set', await deferredSv.reregister());
        result = await getDeferredSvSummary(params, deferredSv.key, controller.signal);
      }
      if (controller.signal.aborted) return;
      if (result.stale) {
        // The reads or their filters changed since the load (another window): reload, rows and summary together;
        // once per request (a second stale answer for it says so instead of reloading again).
        setSvSummary(null);
        const request = `${datasetId}|${deferredSv.key ?? deferredSv.params.toString()}`;
        if (staleSvReloadRef.current !== request) {
          staleSvReloadRef.current = request;
          releaseReadRegions(datasetId);
          useBrowserStore.getState().triggerRefresh();
        } else {
          setWarning('The SV band is out of date for these reads. Reload the region to try again.');
        }
      } else {
        setSvSummary(result.summary);
      }
    })().catch(error => {
      if (controller.signal.aborted || (error instanceof DOMException && error.name === 'AbortError')) return;
      console.error('SV summary failed:', error);
      setWarning('The SV band could not be computed for these reads. Reload the region to try again.');
    }).finally(() => {
      if (!controller.signal.aborted) setSvSummaryPending(false);
    });
    return () => controller.abort();
  }, [deferredSv, datasetId]);

  // Fetch coverage data when zoomed out past maxRegionForReads
  useEffect(() => {
    if (!activeRef.current) { skippedCoverageRef.current = true; return; }
    const regionWidth = end - start;
    if (regionWidth <= maxRegionForReads || linkedSessionId || !chrom || end <= start) {
      setCoverage(null);
      return;
    }

    const controller = new AbortController();
    const bins = Math.max(100, Math.min(width, 2000));
    const lift = { liftHap, liftKey, refreshGeneration };
    const key = coverageRequestKey(datasetId, chrom, start, end, bins, showDuplicateReads, lift, showQcFailReads, hideUncalledReads,
      `${minFootprints}/${minFpQuality}/${spanningOnly ? 's' : ''}/g${coverageGap}/${readStrand ?? ''}`);

    getCoverage(chrom, start, end, bins, datasetId, { signal: controller.signal }, showDuplicateReads, lift, showQcFailReads, hideUncalledReads,
      { spanning: !!spanningOnly, minFootprints, minFpQuality, strand: readStrand ?? null })
      .then(result => {
        if (controller.signal.aborted) return;
        setCoverage({ key, data: result.coverage, max: result.max,
          reads: typeof result.reads === 'number' ? result.reads : null, live_lift: result.live_lift });
      })
      .catch(err => {
        if (controller.signal.aborted) return;
        if (err instanceof DOMException && err.name === 'AbortError') return;
        console.error('Failed to fetch zoomed-out coverage:', err);
        setCoverage(null);
      });

    return () => controller.abort();
  }, [chrom, start, end, datasetId, width, linkedSessionId, maxRegionForReads, showDuplicateReads, showQcFailReads, hideUncalledReads, minFootprints, minFpQuality, spanningOnly, coverageGap, liftHap, liftKey, refreshGeneration, coverageRevealTick, readStrand]);

  // Derive displayReads: apply client-side filters and ordering only
  const { displayReads, profileReads, displaySampleCount } = useMemo(() => {
    const deriveStarted = nowMs();
    const finish = (
      result: { displayReads: CompactRead[]; profileReads: CompactRead[]; displaySampleCount: number },
      reason: string,
    ) => {
      logPerfTiming('read.derive', nowMs() - deriveStarted, {
        datasetId,
        reason,
        inputReads: reads?.length ?? 0,
        displayReads: result.displayReads.length,
        profileReads: result.profileReads.length,
        linked: Boolean(linkedSessionId && linkedRegion),
        hasFilter,
        hasCluster,
        hasClusterFocus,
        jupyterFilter: hasJupyterFilter,
        sorted: myReadSortOrder.length > 0 || myJupyterOrder.length > 0 || hasCluster,
      }, 30);
      return result;
    };

    if (!reads || reads.length === 0) {
      return finish({ displayReads: [], profileReads: [], displaySampleCount: 0 }, 'empty');
    }
    const duplicateFilteredReads = reads.filter(read => (showDuplicateReads || !read.duplicate) && (showQcFailReads || !read.qcfail) && keepsSignal(read.signal, signalFilters));

    const displayMax = Math.max(1, Math.min(200_000, allReadsDisplayCap || DEFAULT_ALL_READS_DISPLAY_CAP));
    const profileLimit = backgroundReadCap == null
      ? Number.POSITIVE_INFINITY
      : Math.max(1, Math.min(1_000_000, backgroundReadCap));
    const fitLimit = exportMatchedReadCount != null
      ? Math.min(exportMatchedReadCount, displayMax)
      : readDisplayMode === 'all'
        ? Number.POSITIVE_INFINITY
        : Math.min(
          downsampleCount && downsampleCount > 0 ? downsampleCount : Number.POSITIVE_INFINITY,
          displayCapacity(height, readRowHeight, readSeparatorMode, readSeparatorMinHeight, readSeparatorWidth),
          displayMax,
        );
    const sampleDisplayReads = exportMatchedReadCount != null || readDisplayMode !== 'all';
    const finalize = (sortedReads: CompactRead[]) => ({
      profileReads: profileLimit === Number.POSITIVE_INFINITY
        ? sortedReads
        : sampleReadsForFit(sortedReads, Math.floor(profileLimit), sampleSeed),
      displayReads: keepPinnedReads(
        sampleDisplayReads
          ? sampleReadsForFit(sortedReads, Math.max(1, Math.floor(fitLimit)), sampleSeed)
          : sortedReads.slice(0, displayMax),
        sortedReads,
        pinnedList,
      ),
      displaySampleCount: sortedReads.length,
    });

    if (linkedSessionId && linkedRegion) {
      let filteredReads = duplicateFilteredReads;

      // null: no filter. An empty set is a filter that matches nothing (e.g. the
      // two windows share no molecules), not "no filter".
      if (linkedFilteredIds) {
        filteredReads = filterReadsByReadIdSet(duplicateFilteredReads, linkedFilteredIds);
        if (DEBUG) console.log(`[${panelLabel}] Coordinated filter: ${reads.length} -> ${filteredReads.length} reads`);
      }

      return finish(finalize(filteredReads), 'linked');
    }

    try {
      let filteredReads = duplicateFilteredReads;

      if (excludeIds && excludeIds.size > 0) {
        filteredReads = filteredReads.filter(r => {
          return !readIdKeys(r).some(id => excludeIds.has(id) || excludeIds.has(stripSegmentSuffix(id)));
        });
      }

      if (hasJupyterFilter && jupyterFilterSet) {
        filteredReads = jupyterFilterSet.size === 0 ? [] : filterReadsByReadIdSet(filteredReads, jupyterFilterSet);
      }

      if (splitFilteredReadIds) {
        filteredReads = splitFilteredReadIds.size === 0 ? [] : filterReadsByReadIdSet(filteredReads, splitFilteredReadIds);
      }

      if (hasFilter && myFilteredReadIds) {
        const beforeCount = filteredReads.length;
        filteredReads = myFilteredReadIds.size === 0 ? [] : filterReadsByReadIdSet(filteredReads, myFilteredReadIds);

        if (panelLabel) {
          if (DEBUG) console.log(`[${panelLabel}] Filter: ${beforeCount} reads -> ${filteredReads.length} (filter has ${myFilteredReadIds.size} IDs)`);
          if (filteredReads.length === 0 && beforeCount > 0) {
            const sampleReadIds = reads.slice(0, 3).map(r => r.id);
            const sampleFilterIds = Array.from(myFilteredReadIds).slice(0, 3);
              if (DEBUG) console.log(`  Sample read IDs: ${sampleReadIds.join(', ')}`);
            if (DEBUG) console.log(`  Sample filter IDs: ${sampleFilterIds.join(', ')}`);
          }
        }
      }

      filteredReads = filterReadsByBranchScope(filteredReads, !!branchReadScopeActive, branchReadIds);

      if (savedFitActive && savedFitReadIds && savedFitReadIds.size > 0) {
        filteredReads = filteredReads.filter(r => {
          const aid = r.analysis_id;
          return (aid != null && savedFitReadIds.has(aid)) || savedFitReadIds.has(r.id);
        });
      } else if (hasMixedOpaqueScope && !unfilteredDynamic && !hasClusterFocus && !branchReadScopeActive && effectiveClusteredIds && effectiveClusteredIds.size > 0) {
        // Mirror reads.py: when a stable unfocused clustering + mixed opaque filter fetched
        // an unrestricted/superset pool, reapply clustered membership before display sampling (Round 21 M5).
        filteredReads = filterReadsByReadIdSet(filteredReads, effectiveClusteredIds);
      }

      if (hasClusterFocus && myClusterFocus) {
        filteredReads = filteredReads.filter(r => {
          const cluster = clusterAssignmentForRead(myClusterAssignments, r);
          return cluster !== undefined && myClusterFocus.has(cluster);
        });
      }

      // (Clusters first, in the shared order; a notebook's read order sorts within each cluster: readFilter.ts.)
      const sorted = orderDisplayedReads(filteredReads, { jupyterOrder: myJupyterOrder, readSortOrder: myReadSortOrder,
        clusterOrder: myClusterOrder, assignments: myClusterAssignments, hasCluster });

      return finish(finalize(sorted), 'standard');
    } catch (err) {
      console.error('Error deriving display reads:', err);
      return finish({ displayReads: [], profileReads: [], displaySampleCount: 0 }, 'error');
    }
  }, [reads, signalFilters, showDuplicateReads, showQcFailReads, datasetId, hasJupyterFilter, jupyterFilterSet, hasFilter, myFilteredReadIds, splitFilteredReadIds,
      myJupyterOrder, myReadSortOrder, hasCluster, myClusterOrder, myClusterAssignments, hasClusterFocus, myClusterFocus,
      linkedSessionId, linkedRegion, linkedFilteredIds, excludeIds, branchReadIds, branchReadScopeActive, panelLabel,
      savedFitActive, savedFitReadIds, hasMixedOpaqueScope, unfilteredDynamic, effectiveClusteredIds,
      readDisplayMode, downsampleCount, allReadsDisplayCap, backgroundReadCap, height, readRowHeight, readSeparatorMode, readSeparatorMinHeight, readSeparatorWidth, exportMatchedReadCount, sampleSeed, pinnedKey]);

  // Fetch overlay marks when region or overlays change. They belong to this
  // panel's region (a copy at another locus fetches its own), so they're kept
  // here rather than in the shared store, tagged with the region they're for.
  const modificationOverlays = useBrowserStore(s => s.modificationOverlays);
  const overlayRegionKey = `${chrom}:${start}-${end}`;
  const [panelOverlayMarks, setPanelOverlayMarks] = useState<{ key: string; marks: Record<string, Record<string, number[]>> }>({ key: '', marks: {} });
  useEffect(() => {
    if (modificationOverlays.length === 0) return;
    const controller = new AbortController();
    const key = `${chrom}:${start}-${end}`;

    const fetchAllOverlayMarks = async () => {
      for (const overlay of modificationOverlays) {
        if (controller.signal.aborted) return;
        try {
          const result = await getOverlayMarks(overlay.id, chrom, start, end, { signal: controller.signal });
          if (!controller.signal.aborted && result.marks) {
            setPanelOverlayMarks(prev => ({
              key,
              marks: { ...(prev.key === key ? prev.marks : {}), [overlay.id]: result.marks },
            }));
          }
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
          console.error(`Failed to fetch overlay marks for ${overlay.id}:`, err);
        }
      }
    };

    fetchAllOverlayMarks();
    return () => { controller.abort(); };
  }, [chrom, start, end, modificationOverlays]);

  const coverageKey = coverageRequestKey(datasetId, chrom, start, end, Math.max(100, Math.min(width, 2000)), showDuplicateReads,
    { liftHap, liftKey, refreshGeneration }, showQcFailReads, hideUncalledReads,
    // (The strand part as the request's key: 66f588a6d added it there only, so no coverage ever matched.)
    `${minFootprints}/${minFpQuality}/${spanningOnly ? 's' : ''}/g${coverageGap}/${readStrand ?? ''}`);
  const currentCoverage = coverage && coverage.key === coverageKey ? coverage : null;
  const coverageData = currentCoverage?.data ?? null;
  const coverageMax = currentCoverage?.max ?? 0;
  const coverageReads = currentCoverage?.reads ?? null;

  const overlayMarks = panelOverlayMarks.key === overlayRegionKey ? panelOverlayMarks.marks : EMPTY_OVERLAY_MARKS;

  return {
    overlayMarks,
    reads,
    totalReads,
    totalOverlappingReads,
    totalSpanningReads,
    workingReads,
    hiddenByMinFootprints,
    workingSampling,
    inScopeBeforeFilters,
    firstPaint,
    /** The request names the reads it wants (filter_ids / filter_set: a cluster cohort, a branch, a read filter). */
    readScoped: Boolean(requestFilterKey),
    loading,
    fetchFailed,
    fetchError,
    fullSetFailed,
    hasMethylationData,
    warning,
    displayReads,
    profileReads,
    displaySampleCount,
    fetchSequenceRef,
    currentDataSequenceRef,
    dataPolicyRef,
    dataSequence,
    coverageData,
    coverageMax,
    coverageReads,
    coverageLiveLift: currentCoverage?.live_lift ?? null,
    dataViewportKey,
    serverMetaprofile,
    fulfilledReadFetchCount,
    svSummary,
    /** A large named load's SV summary is still coming (the band fills in when it arrives). */
    svSummaryPending,
  };
}
