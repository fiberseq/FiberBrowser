import { stampReference } from '../utils/regionReference';
import {
  WORKSPACE_GENERATION_HEADER,
  getObservedWorkspaceGeneration,
  workspaceGenerationHeaders,
} from '../features/checkpoints/workspaceGeneration';
import type { CaptureRegion } from '../types/capture';
import { alignImportedMetaChrom, metaLocusSessionPayload, restoreMetaLocusSession } from '../features/metaLocus/metaLocusStore';
import { isMetaChrom } from '../features/metaLocus/metaChrom';
import { migratePeakSnapshot } from '../features/hub/peakMigration';
import { adoptLegacyRuns, resetLegacyRuns } from '../features/hub/legacyRuns';
import { resetGraphHub } from '../features/graphPanel/hubProvider';
import { dualWriteFrontend, migrateHubSession, restoreHubOnly, withLegacyHubSelection } from '../features/hub/migration';
import { normalizeSvConflictOptions } from '../utils/svConflicts';
import { duringSessionRestore } from '../utils/sessionRestore';
import { bumpDatasetGeneration } from '../utils/startupDatasets';
import { validateMatchedState } from '../utils/matchedRegions';
import { normalizeFeatureRefs } from '../stores/featureStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { setSplitSessionFallback, splitSessionReads } from '../utils/splitPanels';
import { normalizePinnedMotifs } from '../utils/pinnedMotifs';
import { clampMotifP, normalizeCustomMotifs, normalizeScoreMode } from '../utils/motifSettings';
import { storeExtensions } from '../stores/storeExtensions';
import { missingPacksNote, missingSessionPacks, usesPackParts, withoutMissingPackState } from './sessionPacks';
import { applyExcludedReads, applyPinnedReads, useReadActionsStore } from '../stores/readActionsStore';
import { useBrowserStore } from '../stores/browserStore';
import { DEFAULT_MIN_FOOTPRINTS, normalizeMinFootprintsRelaxed } from '../stores/uiSlice';
import { restoredMergeSettings, serializeState } from '../stores/historySlice';
import { normalizeClusterViewSettings } from '../utils/clusterViewSettings';
import { galleryForSave, restoreGallery } from '../features/plots/gallery';
import { normalizeMergeLog } from '../stores/clusterMergeLog';
import type { SerializedDataset, Snapshot } from '../stores/historySlice';
import { deserializeSets } from '../stores/hydration';
import { migrateSitePanels, withSiteLockSuppressed } from '../stores/siteLock';
import { migratePanelTracks } from '../stores/utils';
import { legacyFindPanelsIfOn, migrateFindIfOn } from '../features/hub/hubMigration';
import { legacyVariantsPanelsIfOn, migrateVariantsIfOn } from '../features/variants/variantsMigration';
import { canonicalPanelType, migratePanelAliases } from '../plugins/registry';
import type { PanelConfig } from '../types';
import { coerceSidebarSection, migrateColormap, normalizeAnalysisFilterRules, normalizeAnalysisSortRules, normalizeClusterFeatureRules, normalizeFootprintGroups, normalizeTranscriptionStateFilters } from '../stores/utils';
import { applyCoaccSettings } from '../stores/coaccStore';
import { applyDafcSettings, serializeDafcSettings } from '../stores/dafcPersistence';
import { useDafcStore } from '../stores/dafcStore';
import { loadDafc } from './dafc';
import { projectionForSave, restoreSavedProjection } from '../utils/projectionExport';
import { buildSessionManifest } from '../utils/sessionManifest';
import { normalizeAnnotationLayer, normalizeLayerToggleMap } from '../utils/layerAliases';
import { fetchApiResponse, fetchJson } from './sharedFetch';
import { referenceHeaders, underReference } from '../utils/referenceContract';
import { getTracks, type TrackListEntry } from './tracks';
import { emitTutorialEvent } from '../utils/tutorialEvents';
import { useRegionCatalogStore } from '../stores/regionCatalogStore';
import { normalizeHighlights } from '../stores/highlightSlice';
import { normalizeSvCarrierEvidence, normalizeClusterGroupLabels, normalizeSvSplits } from '../stores/svSlice';
import { clampMinSvLen, SV_MIN_LEN_DEFAULT, clampMinSvSupport, SV_MIN_SUPPORT_DEFAULT, clampMinSvVaf, SV_MIN_VAF_DEFAULT } from '../components/tracks/read-track/svDrawing';
import { DEFAULT_CLASS_REGION_MODE, isClassRegionMode } from '../utils/classRegion';
import { CLASS_REGION_RESET_EVENT } from '../utils/analysisCommands';
import { normalizeSignalFilters } from '../utils/signalFilters';
import { restoreDifferencesSession, restoreHistoricalMembership, legacySplitDefinitions } from '../features/differences/session';
import { markReferenceChosen } from '../stores/referenceNoticeStore';
import { usePopoutTreeStore } from '../features/popoutTree/popoutTreeStore';
import type { PopoutTreePayload } from '../features/popoutTree/types';
import { restoreSavedClusterRefills, serializeClusterRefills } from '../features/checkpoints/refillPersistence';
import { setWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';
import { runCoordinatedWork } from '../features/checkpoints/hydrationCoordinator';
import { labSessionHeaders } from '../utils/labServer';
import { useWorkspaceStore } from '../features/plots/workspace';
import { adoptRestoredReadSettings, type ServerReadSettings } from '../hooks/readSettingsJoin';
import type { HiddenReads } from '../utils/panelDisplayScope';

export { deserializeSets } from '../stores/hydration';

const API_BASE = '/api';

export const SESSION_PRE_VIEWPORT_KEYS = [
  'viewMode', 'sortMode', 'sortSelection', 'filterMode', 'spanningOnly', 'downsampleCount', 'readDisplayMode', 'loadAllReads', 'allReadsDisplayCap', 'backgroundReadCap', 'clusterPreparationCount', 'analysisSampleCount', 'analysisSampleSeed', 'classRegionMode',
  'clusterK', 'clusterResolution', 'clusterMethod', 'clusterOrderScope', 'clusterPeakMode', 'clusterFeatureRules', 'analysisSortRules', 'analysisFilterRules', 'subnucleosomalThreshold', 'accessibilityThreshold',
  'mergeMinFraction', 'mergeMaxSimilarity', 'mergeStrategy', 'mergeThresholds', 'clusterViewSettings',
  'enabledModTypes', 'cachedLayerTypes', 'legacyLayerInference', 'legacyNucMinSize', 'clickTargetLayer', 'footprintAnalysisLayer',
  'fillSmallGaps', 'fillGapSize', 'hideTerminalGaps', 'terminalGapThreshold', 'hideShortEndFootprints', 'minFpQuality', 'minFootprints', 'minFootprintsAuto', 'minFootprintsBeforeAllReads', 'minFootprintsRelaxed', 'minFootprintsAutoRelax', 'minFootprintsAutoRelaxMin', 'minFootprintsAutoRelaxed', 'showDuplicateReads', 'showQcFailReads', 'signalFilters',
  'enabledCigarTypes', 'svDisplayEnabled', 'svMinLen', 'svMinSupport', 'svMinVaf', 'svConflictOptions', 'isReversed', 'darkMode', 'peakSettings', 'activeColormap', 'fillReadHeight', 'showHiddenTrackStrip',
  'readSeparatorMode', 'readSeparatorMinHeight', 'readSeparatorWidth',
  'showReadTooltip', 'showCoverageHistogram', 'maxRegionForReads', 'motifThreshold', 'readRowHeight',
  'readScrollOffsets', 'showGenomeOverview', 'publicMode',
  'panels', 'navigationMode', 'editMode', 'fullViewPanelId', 'sessionName', 'uiScale', 'collapsedRows', 'analysisStripCollapsed', 'cooccClusterSelections',
  'navigatorRegions', 'highlights',
  'hiddenStripPanels',
  'captureRegions', 'capturePadding',
  'footprintCrossHighlight',
  'savedClusters',
  'catalog', 'compositeTracks', 'savedTracks',
  'peakRules',
  'commandHistory',
] as const;

export const SESSION_POST_VIEWPORT_KEYS = [
  'clusterAssignments', 'clusterPreparationSamples', 'clusterOrder', 'clusterLabelSpace', 'clusterPatterns', 'clusterCentroids',
  'clusterPeakWidths', 'clusterModelLabelSpace', 'clusterModelSignature', 'clusterModelFitKeys', 'clusterMetricCohort', 'clusterPeakRegions', 'clusterWindowPeaks', 'clusterMatchedRun',
  'clusterTreeNodes', 'clusterTreeRootIds', 'activeClusterTreeNodeId',
  'dynamicClustering', 'dynamicOverlapMode', 'clusterRefill', 'clusterRefillMaxDistance', 'readSortOrder', 'readStateDetails',
  'peaksByRule', 'selectedPeaks', 'peakModes', 'peaksLocked',
  'clusterFocus', 'selectedClusters', 'filteredReadIds', 'readFilterSources', 'selectedReadIds', 'selectedDatasets',
  // Navigating to another chromosome clears these too.
  'selectedGenes', 'transcriptionStateFilters', 'selectedFootprints', 'footprintGroups',
  'showRelativeCoords', 'relativeTSS', 'relativeGene',
  // The Projection tab's latest map (export columns), with the clustering it was drawn for.
  'readProjection',
  // The merges since the last clustering (Unmerge / Merge again).
  'clusterMergeLog',
  // SV allele splits (the groups' definition) and their group names.
  'svSplits', 'clusterGroupLabels', 'svCarrierEvidence', 'differencesSession',
  // Selected features (Cluster / Sort / Filter on features).
  'selectedFeatures',
] as const;

/** Intentional global UI preferences preserved across replacements when omitted by a snapshot (R10-M05). */
export const GLOBAL_UI_PREFERENCE_KEYS = new Set<string>([
  'darkMode',
  'uiScale',
  'showReadTooltip',
  'showCoverageHistogram',
  'maxRegionForReads',
  'readRowHeight',
  'fillReadHeight',
  'showHiddenTrackStrip',
  'readSeparatorMode',
  'readSeparatorMinHeight',
  'readSeparatorWidth',
  'showGenomeOverview',
  'publicMode',
]);

/** Pre-viewport experiment state owned by a session/checkpoint: reset in Step 4 BEFORE applying
 * SESSION_PRE_VIEWPORT_KEYS so empty replacements never inherit prior experiment state while non-empty
 * imports preserve their own saved values (R10-M05). In checkpointMode, EVERY non-preference key in
 * SESSION_PRE_VIEWPORT_KEYS is reset to store initial defaults before applying snapshot values. */
const SESSION_PRE_VIEWPORT_EXPERIMENT_RESET_KEYS = [
  'savedTracks', 'captureRegions', 'savedClusters', 'catalog', 'compositeTracks',
  'peakRules', 'navigatorRegions', 'highlights', 'cooccClusterSelections',
  'footprintCrossHighlight', 'hiddenStripPanels', 'commandHistory', 'sessionName',
  'fullViewPanelId', 'readScrollOffsets',
] as const;

/** Post-viewport analysis state owned by a session: reset in Step 7 BEFORE applying SESSION_POST_VIEWPORT_KEYS (R8-M04, R9-M05, R10-M05). */
const SESSION_OWNED_ANALYSIS_KEYS = [
  'clusterAssignments', 'clusterRefillInfo', 'clusterDynamicAdded', 'clusterPreparationSamples', 'clusterOrder', 'clusterLabelSpace', 'clusterPatterns', 'clusterCentroids',
  'clusterPeakWidths', 'clusterModelLabelSpace', 'clusterModelSignature', 'clusterModelFitKeys', 'clusterMetricCohort', 'clusterPeakRegions', 'clusterWindowPeaks', 'clusterMatchedRun',
  'clusterTreeNodes', 'clusterTreeRootIds', 'activeClusterTreeNodeId',
  'dynamicClustering', 'dynamicOverlapMode', 'clusterRefill', 'clusterRefillMaxDistance', 'readSortOrder', 'readStateDetails',
  'peaksByRule', 'selectedPeaks', 'peakModes', 'peaksLocked',
  'clusterFocus', 'selectedClusters', 'filteredReadIds', 'readFilterSources', 'selectedReadIds', 'selectedDatasets',
  'selectedGenes', 'transcriptionStateFilters', 'selectedFootprints', 'footprintGroups',
  'showRelativeCoords', 'relativeTSS', 'relativeGene',
  'readProjection', 'clusterMergeLog', 'svSplits', 'clusterGroupLabels', 'svCarrierEvidence', 'differencesSession', 'selectedFeatures',
  'correspondenceScans',
] as const;

/**
 * Collect all saveable frontend UI state from the Zustand store.
 * Returns the full SerializedState so session export captures everything
 * (clustering, filters, selections, footprint groups, etc.).
 */
export function collectFrontendState(): Record<string, unknown> {
  const s = useBrowserStore.getState();
  const frontendState = serializeState(s) as unknown as Record<string, unknown>;
  frontendState.dafcSettings = serializeDafcSettings();
  frontendState.annotationSettings = {
    annotationFiles: s.annotationFiles,
    enabledAnnotationTypes: s.enabledAnnotationTypes,
    annotationThresholds: s.annotationThresholds,
    annotationColors: s.annotationColors,
    annotationOpacityMin: s.annotationOpacityMin,
    annotationOpacityMax: s.annotationOpacityMax,
  };
  frontendState.primerState = {
    ...s.primer,
    designing: false,
    error: null,
  };
  frontendState.supplementalUiState = {
    bookmarks: s.bookmarks,
    selectedPanelIds: [...s.selectedPanelIds],
    dismissedPanelTypes: [...s.dismissedPanelTypes],
    activeSection: s.activeSection,
    // Older builds read the accordion's open sections.
    openSections: [s.activeSection],
  };
  // The Regions panel's catalogs (not in undo snapshots: stores/regionCatalogStore.ts).
  frontendState.regionCatalogs = useRegionCatalogStore.getState().sessionPayload();
  // The Plots Gallery: every plot made, with its data, thumbnail and browser state (features/plots/gallery.ts; not in
  // undo snapshots, which it holds copies of).
  frontendState.plotsGallery = galleryForSave();
  // The meta-locus (features/metaLocus): the pool's spec, seed, working-set size and refilled reads (null: none).
  frontendState.metaLocus = metaLocusSessionPayload();
  // Split panels carry their membership rule (panels[].readSubset); their read names too, used only when a rule's run
  // is gone when the session reopens (utils/splitPanels.ts).
  frontendState.splitPanelReads = splitSessionReads();
  // Completed cluster refill results (kept separately from fit-only `clusterAssignments` so reopened sessions and
  // checkpoints restore refill membership without refitting while keeping fit-only exports & refill-off exact).
  const savedRefills = serializeClusterRefills(s, useReadActionsStore.getState().excludedReadIds as HiddenReads);
  if (savedRefills) frontendState.savedClusterRefills = savedRefills;
  const pinnedReadIds = useReadActionsStore.getState().pinnedReadIds;
  if (pinnedReadIds.length > 0) frontendState.pinnedReadIds = [...pinnedReadIds];
  if (s.jupyterReadFilter && Object.keys(s.jupyterReadFilter).length > 0) {
    frontendState.jupyterReadFilter = Object.fromEntries(
      Object.entries(s.jupyterReadFilter).map(([k, v]) => [k, Array.isArray(v) ? [...v] : v]),
    );
  }
  if (s.jupyterReadOrder && Object.keys(s.jupyterReadOrder).length > 0) {
    frontendState.jupyterReadOrder = Object.fromEntries(
      Object.entries(s.jupyterReadOrder).map(([k, v]) => [k, Array.isArray(v) ? [...v] : v]),
    );
  }
  const wsView = useWorkspaceStore.getState();
  frontendState.workspaceView = { view: wsView.view, plotsTab: wsView.plotsTab };
  frontendState.sessionManifest = buildSessionManifest(s);
  // Which plugin packs wrote parts of this session (serializeState's `packs`: a build without one leaves them out,
  // and says so).
  // The latest Clusters > Projection map (per-read coordinates and the
  // parameters that rebuild it), kept with the clustering it was drawn for.
  // (Only while it is still the map of these inputs: the import signs it again.)
  const projection = projectionForSave(s);
  if (projection) frontendState.readProjection = projection;
  // The hub's view of the selection, for 3.1.x readers (HUB_32 P2 dual-write), and a legacy panel for the hub's
  // active Find tab, so 3.1.x opens it (sessionLegacyPanels; hubMigration.ts); and the lens Variants › Inspect holds as
  // a minimized Insertion lens panel, so 3.2.0 shows it (variantsMigration.ts).
  return withLegacyHubSelection(legacyVariantsPanelsIfOn(legacyFindPanelsIfOn(dualWriteFrontend(frontendState))));
}

/**
 * Export the current session: POST frontend + viewport state to backend,
 * which merges with server-side state and returns full session JSON.
 * Returns a Blob for file download.
 */
export interface ExportSessionOptions {
  /** When true, exports a v3.0 session file containing all retained checkpoints of this project. */
  includeCheckpoints?: boolean;
}

export async function exportSession(options: ExportSessionOptions = {}): Promise<Blob> {
  const s = useBrowserStore.getState();

  // Include labeled history timeline for reproducibility
  const historyLabels = s.getHistoryLabels().map(h => ({
    label: h.label,
    timestamp: h.timestamp,
  }));

  // Include full history snapshots for reproducibility
  const historyStack: Snapshot[] = s._historyStack;

  const frontendState = collectFrontendState();
  // Embed full history in frontend_state so it persists through backend passthrough
  if (historyStack.length > 0) {
    frontendState.historySnapshots = historyStack.map(snapshot => ({ ...snapshot, state: withLegacyHubSelection(legacyVariantsPanelsIfOn(dualWriteFrontend(snapshot.state as unknown as Record<string, unknown>))) }));
    frontendState.historyPointer = s._historyPointer;
  }

  const body = {
    chrom: s.chrom,
    start: s.start,
    end: s.end,
    frontend_state: frontendState,
    history: historyLabels.length > 0 ? historyLabels : undefined,
    ...(options.includeCheckpoints ? { include_checkpoints: true } : {}),
  };

  // The session names the reference the page shows: the server refuses another than its own (audit 63 e8).
  return underReference(async () => {
    const response = await fetchApiResponse(`${API_BASE}/session/export`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...referenceHeaders(), ...labSessionHeaders() },
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      let detail: unknown = '';
      try { detail = (await response.clone().json())?.detail ?? ''; } catch { /* not JSON */ }
      throw Object.assign(new Error(`Export failed: ${response.status}`), { status: response.status, detail });
    }
    const blob = await response.blob();
    // Guard against malformed error JSON returned with a 200 status.
    const rawText = typeof blob?.text === 'function'
      ? await blob.text()
      : (typeof response.clone === 'function' && typeof response.clone().text === 'function'
          ? await response.clone().text()
          : null);
    if (typeof rawText === 'string') {
      try {
        const parsed = JSON.parse(rawText);
        if (parsed && typeof parsed === 'object' && parsed.success === false) {
          const msg = String(parsed.detail ?? parsed.message ?? parsed.error ?? 'Session export failed');
          throw new Error(msg);
        }
      } catch (err) {
        if (err instanceof SyntaxError) throw new Error('Session export returned invalid JSON');
        throw err;
      }
    }
    return blob;
  });
}

/** Export and immediately download the current session using a stable,
 * human-readable filename. Shared by the top-bar shortcut and the detailed
 * session controls so both entry points produce identical files. */
export async function downloadSession(
  sessionName?: string | null,
  options?: ExportSessionOptions,
): Promise<string> {
  const blob = await exportSession(options);
  // YYYYMMDD_HHMMSS (UTC); the old slice kept the '.' before milliseconds.
  const iso = new Date().toISOString();
  const timestamp = `${iso.slice(0, 10).replace(/-/g, '')}_${iso.slice(11, 19).replace(/:/g, '')}`;
  const slug = sessionName
    ? sessionName.replace(/\s+/g, '_').replace(/[^a-zA-Z0-9_-]/g, '')
    : '';
  const filename = slug
    ? `${slug}_${timestamp}.json`
    : `fiberhmm_session_${timestamp}.json`;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
  emitTutorialEvent('session_saved');
  return filename;
}

export type SessionFileStatus = 'ok' | 'missing' | 'changed';

export interface SessionFileEntry {
  kind: string;
  label: string;
  path: string;
  resolved_path: string;
  status: SessionFileStatus;
  relinked: boolean;
}

export interface SessionFileCheck {
  files: SessionFileEntry[];
  /** Files on a cluster (ssh:// references) and whether their host is connected. */
  remote?: import('./remote').RemoteRefsStatus;
  /** Saved path -> path on this computer. Pass back to importSession. */
  mapping: Record<string, string>;
  missing: number;
  changed: number;
  /** For v3.0 session files carrying checkpoints: how many checkpoints are bundled. */
  checkpoint_count?: number;
}

/**
 * Check which of a session's local input files exist on this computer.
 * `anchor` (one located file) and `searchRoot` (a folder to search) extend
 * the returned mapping to the other missing files.
 */
export async function checkSessionFiles(
  sessionJson: Record<string, unknown>,
  options: {
    mapping?: Record<string, string>;
    anchor?: { old: string; new: string };
    searchRoot?: string;
  } = {},
): Promise<SessionFileCheck> {
  return fetchJson(`${API_BASE}/session/check_files`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      session: sessionJson,
      mapping: options.mapping ?? null,
      anchor: options.anchor ?? null,
      search_root: options.searchRoot ?? null,
    }),
  });
}

/**
 * Import a session from parsed JSON, then apply the returned state
 * to the frontend store without a page reload.
 */
/** Read a session JSON that is on the server's disk (Load File, drag and drop). */
export async function readSessionFile(path: string): Promise<{ success: boolean; session?: Record<string, unknown>; error?: string }> {
  const response = await fetchApiResponse(`${API_BASE}/session/read?path=${encodeURIComponent(path)}`, { method: 'POST' });
  return response.json();
}

/** Allowlisted portable display keys in frontend.annotationSettings (R11-H08). */
const PORTABLE_ANNOTATION_SETTING_KEYS = [
  'enabledAnnotationTypes',
  'annotationThresholds',
  'annotationColors',
  'annotationOpacityMin',
  'annotationOpacityMax',
] as const;

export interface ImportSessionOptions {
  /** For v3.0 session files carrying project checkpoints: import them into a fresh local project (default true). */
  importCheckpoints?: boolean;
  /** Pin the originating workspace generation captured before safety backup started. */
  expectedGeneration?: number | null;
  /** Pin the originating checkpoint project identity captured before safety backup started (R5-4). */
  expectedProjectId?: string | null;
  /** Operation-scoped protection token minted by the safety backup so long imports cannot lose their backup (R11-H10). */
  protectionToken?: string | null;
}

export async function importSession(
  sessionJson: Record<string, unknown>,
  pathMapping?: Record<string, string>,
  options?: ImportSessionOptions,
): Promise<Record<string, unknown>> {
  // A session the user opens carries its own reference: the user's choice.
  markReferenceChosen();
  return duringSessionRestore(() => importSessionNow(sessionJson, pathMapping, options));
}

async function importSessionNow(
  sessionJson: Record<string, unknown>,
  pathMapping?: Record<string, string>,
  options?: ImportSessionOptions,
): Promise<Record<string, unknown>> {
  const payload: Record<string, unknown> = { session: sessionJson };
  if (pathMapping && Object.keys(pathMapping).length > 0) {
    payload.path_mapping = pathMapping;
  }
  if (options?.importCheckpoints !== undefined) {
    payload.import_checkpoints = options.importCheckpoints;
  }
  if (options?.protectionToken) {
    payload.protection_token = options.protectionToken;
  }
  const genHeaders = typeof options?.expectedGeneration === 'number'
    && Number.isFinite(options.expectedGeneration)
    && options.expectedGeneration >= 1
    ? { [WORKSPACE_GENERATION_HEADER]: String(Math.floor(options.expectedGeneration)) }
    : workspaceGenerationHeaders();
  const projectHeaders: Record<string, string> = options?.expectedProjectId
    ? { 'X-FiberBrowser-Project-Id': options.expectedProjectId }
    : {};
  const response = await fetchApiResponse(`${API_BASE}/session/import`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...genHeaders, ...projectHeaders, ...labSessionHeaders() },
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    let message = `Import failed: ${response.status}`;
    try {
      const errBody = await response.clone().json();
      if (errBody?.message || errBody?.detail || errBody?.error) {
        message = String(errBody.message ?? errBody.detail ?? errBody.error);
      }
    } catch { /* non-JSON */ }
    throw new Error(message);
  }

  const result = await response.json();
  if (!result.success) {
    throw new Error(result.error || result.message || 'Import failed');
  }
  if (result.activated === false) {
    const failedCons = Array.isArray(result.results?.consensus_runs_failed)
      ? result.results.consensus_runs_failed.map(String)
      : [];
    const detail = failedCons.length > 0
      ? `Session not activated because frozen consensus runs could not be reconstructed: ${failedCons.join('; ')}`
      : (result.message || 'Session import was not activated because declared dependencies failed reconstruction.');
    return {
      ...result,
      success: false,
      activated: false,
      error: detail,
      _verification: {
        verified: false,
        ...(result.incomplete_consensus_runs || failedCons.length > 0
          ? { incompleteConsensusRuns: true, consensusRunsFailed: failedCons }
          : {}),
      },
    };
  }
  const targetGen = typeof result.workspace_generation === 'number' ? result.workspace_generation : null;
  const buildImportVerification = (hydrated: Record<string, unknown>) => {
    const rejRefills = (hydrated as { _rejectedRefills?: Record<string, string> })._rejectedRefills;
    const malformedFields = (hydrated as { _malformedFields?: string[] })._malformedFields;
    const resultsObj = (hydrated.results ?? {}) as { contact_map_error?: string; consensus_runs_failed?: unknown[] };
    const cmErr = resultsObj.contact_map_error;
    const failedConsensus = Array.isArray(resultsObj.consensus_runs_failed) ? resultsObj.consensus_runs_failed.map(String) : [];
    const incompleteConsensus = Boolean(hydrated.incomplete_consensus_runs || failedConsensus.length > 0);
    const hasProblems = Boolean(
      (rejRefills && Object.keys(rejRefills).length > 0)
      || (malformedFields && malformedFields.length > 0)
      || cmErr
      || incompleteConsensus,
    );
    return {
      verified: !hasProblems,
      ...(rejRefills && Object.keys(rejRefills).length > 0 ? { rejectedRefills: rejRefills } : {}),
      ...(malformedFields && malformedFields.length > 0 ? { malformedFields } : {}),
      ...(cmErr ? { contactMapError: cmErr } : {}),
      ...(incompleteConsensus ? { incompleteConsensusRuns: true, consensusRunsFailed: failedConsensus } : {}),
    };
  };
  if (targetGen !== null) {
    const outcome = await runCoordinatedWork<Record<string, unknown>, Record<string, unknown>>(
      targetGen,
      async () => result,
      async p => {
        const hydrated = await hydrateServerImportResult(p);
        const verification = buildImportVerification(hydrated);
        (hydrated as Record<string, unknown>)._verification = verification;
        return { result: hydrated, verification };
      },
      { verified: false },
      { mode: 'session_import' },
    );
    const obsAfter = getObservedWorkspaceGeneration();
    if (outcome.skippedStale || (typeof obsAfter === 'number' && targetGen < obsAfter)) {
      return { ...result, success: false, stale: true };
    }
    return outcome.result;
  }
  const hydrated = await hydrateServerImportResult(result);
  const verification = buildImportVerification(hydrated);
  if (!verification.verified) {
    (hydrated as Record<string, unknown>)._verification = verification;
  }
  return hydrated;
}

export interface HydrateImportOptions {
  /** True during checkpoint restore: preserves user UI preferences (theme, UI scale), avoids overwriting personal
   *  region catalogs, and resets Undo to one fresh post-restore baseline. */
  checkpointMode?: boolean;
  /** Label for the fresh Undo baseline when `checkpointMode` is true or session has no history. */
  historyBaselineLabel?: string;
}

/**
 * Shared frontend hydration path for both `importSession()` and checkpoint restore.
 */
export async function hydrateServerImportResult(
  result: Record<string, unknown>,
  options: HydrateImportOptions = {},
): Promise<Record<string, unknown>> {
  // Linked-session IDs and their server registry are process-local resources.
  // Never carry a stale ID across a state import; the user can reconnect to a
  // currently live linked session after the portable browser state is loaded.
  useDafcStore.getState().clearLinkedState();
  useDafcStore.setState({
    linkedSessions: [],
    currentLinkedSessionId: null,
    linkedReadCount: 0,
    linkedVersion: 0,
  });

  const contactMap = result.contact_map as { cool_file?: string; bigbed_file?: string | null; current_resolution?: number | null } | undefined;
  const committedCm = result.contact_map_hydrated as {
    loaded?: boolean;
    cool_file?: string | null;
    bigbed_file?: string | null;
    has_bigbed?: boolean;
    resolutions?: number[];
    current_resolution?: number | null;
  } | undefined;
  const targetGenForDafc = typeof result.workspace_generation === 'number' && Number.isFinite(result.workspace_generation)
    ? Math.floor(result.workspace_generation)
    : undefined;
  if (contactMap?.cool_file) {
    try {
      const requestedRes = typeof contactMap.current_resolution === 'number' && Number.isFinite(contactMap.current_resolution)
        ? contactMap.current_resolution
        : undefined;
      const expectedBigbed = typeof contactMap.bigbed_file === 'string' && contactMap.bigbed_file.trim()
        ? contactMap.bigbed_file.trim()
        : null;
      // When the transactional backend commit already staged & swapped the contact map handle
      // (contact_map_hydrated present), hydrate directly from that authoritative server metadata
      // instead of issuing a redundant unpinned mutable POST /api/dafc/load (R11-H13)!
      if (committedCm && typeof committedCm === 'object') {
        if (!committedCm.loaded) {
          throw new Error(`Committed contact map ${contactMap.cool_file} is not loaded on server`);
        }
        if (committedCm.cool_file && committedCm.cool_file !== contactMap.cool_file) {
          throw new Error(`Committed contact map file ${committedCm.cool_file} differs from expected ${contactMap.cool_file}`);
        }
        if (requestedRes !== undefined && committedCm.current_resolution !== requestedRes) {
          throw new Error(`Contact map resolution ${committedCm.current_resolution} differs from expected ${requestedRes}`);
        }
        if (expectedBigbed && (!committedCm.has_bigbed || (committedCm.bigbed_file && committedCm.bigbed_file !== expectedBigbed))) {
          throw new Error(`Contact map BigBed companion ${expectedBigbed} was not reconstructed`);
        }
        useDafcStore.setState(s => ({
          dafcLoaded: true,
          dafcCoolFile: committedCm.cool_file ?? contactMap.cool_file ?? null,
          dafcBigbedFile: committedCm.bigbed_file ?? expectedBigbed,
          dafcHasBigbed: Boolean(committedCm.has_bigbed),
          dafcLoadGeneration: s.dafcLoadGeneration + 1,
          dafcResolutions: Array.isArray(committedCm.resolutions) ? committedCm.resolutions : [],
          dafcResolution: typeof committedCm.current_resolution === 'number' ? committedCm.current_resolution : (requestedRes ?? s.dafcResolution),
        }));
      } else {
        const loaded = await loadDafc(
          contactMap.cool_file,
          expectedBigbed ?? undefined,
          requestedRes,
          targetGenForDafc !== undefined ? { expectedGeneration: targetGenForDafc } : undefined,
        );
        if (!loaded.success) throw new Error(loaded.error || 'Failed to reload contact map');
        if (requestedRes !== undefined && loaded.current_resolution !== requestedRes) {
          throw new Error(`Contact map reloaded at resolution ${loaded.current_resolution} instead of expected ${requestedRes}`);
        }
        if (loaded.cool_file && loaded.cool_file !== contactMap.cool_file) {
          throw new Error(`Contact map reloaded file ${loaded.cool_file} instead of expected ${contactMap.cool_file}`);
        }
        if (expectedBigbed && !loaded.has_bigbed) {
          throw new Error(`Contact map BigBed companion ${expectedBigbed} failed to load`);
        }
        if (expectedBigbed && loaded.bigbed_file && loaded.bigbed_file !== expectedBigbed) {
          throw new Error(`Contact map BigBed companion ${loaded.bigbed_file} differs from expected ${expectedBigbed}`);
        }
        useDafcStore.setState(s => ({
          dafcLoaded: true,
          dafcCoolFile: loaded.cool_file ?? contactMap.cool_file ?? null,
          dafcBigbedFile: loaded.bigbed_file ?? expectedBigbed,
          dafcHasBigbed: Boolean(loaded.has_bigbed),
          dafcLoadGeneration: s.dafcLoadGeneration + 1,
          dafcResolutions: loaded.resolutions,
          dafcResolution: loaded.current_resolution,
        }));
      }
    } catch (error) {
      const results = (result.results ?? {}) as Record<string, unknown>;
      results.contact_map_error = error instanceof Error ? error.message : String(error);
      result.results = results;
      useDafcStore.setState({ dafcLoaded: false, dafcCoolFile: null, dafcBigbedFile: null, dafcHasBigbed: false, dafcResolutions: [] });
    }
  } else {
    useDafcStore.setState({ dafcLoaded: false, dafcCoolFile: null, dafcBigbedFile: null, dafcHasBigbed: false, dafcResolutions: [] });
  }

  // Plugin packs' transient state (a run shown, slow requests and their notices) belongs to the previous session.
  for (const ext of storeExtensions()) ext.onSessionImport?.();
  // Split panels resolve their reads again from their rules (the session's runs), else from the names it kept.
  useSplitPanelStore.setState(s => ({ reads: {}, pending: null, generation: s.generation + 1 }));
  setSplitSessionFallback((result.frontend as Record<string, unknown> | undefined)?.splitPanelReads);
  // A meta-locus whose pool comes back under another id: its contig first, so the restore keeps the analysis on it.
  const aligned = await alignImportedMetaChrom(result);
  const applied = applyImportedState(aligned, options);
  if (applied.rejectedRefills && Object.keys(applied.rejectedRefills).length > 0) {
    (result as Record<string, unknown>)._rejectedRefills = applied.rejectedRefills;
  }
  if (applied.malformedFields && applied.malformedFields.length > 0) {
    (result as Record<string, unknown>)._malformedFields = applied.malformedFields;
  }
  // Parts written by plugin packs this build doesn't have: left out, and said in one line (with the server's view).
  const frontend = result.frontend as Record<string, unknown> | undefined;
  const missing = missingSessionPacks(frontend).filter(p => usesPackParts(frontend, p)).map(p => p.label);
  const serverMissing = ((result.results ?? {}) as { missing_packs?: unknown }).missing_packs;
  const note = missingPacksNote([...missing, ...(Array.isArray(serverMissing) ? serverMissing.map(String) : [])]);
  if (note) result.pack_note = note;
  // Keep the imported timeline and its redo branch for ordinary sessions; checkpoints start a fresh single baseline.
  if (options.checkpointMode) {
    useBrowserStore.setState({ _historyStack: [], _historyPointer: -1 } as any);
    useBrowserStore.getState().pushSnapshot(options.historyBaselineLabel || 'Restore checkpoint', { kind: 'session' });
  } else if (useBrowserStore.getState()._historyStack.length === 0) {
    useBrowserStore.getState().pushSnapshot(options.historyBaselineLabel || 'Import session');
  }
  // The imported tracks carry their own name filters on the server; mirror
  // them (the batch fetch sends these and they override the server's).
  try {
    const { tracks } = await getTracks();
    useBrowserStore.setState({ trackFilters: trackFiltersFromList(tracks) });
  } catch { /* none mirrored: the server applies each track's saved filter */ }

  // Advance applied workspace generation ONLY after all async hydration completes cleanly.
  if (typeof result.workspace_generation === 'number') {
    setWorkspaceGeneration(result.workspace_generation);
  }

  return result;
}

/**
 * Apply server import result to the frontend Zustand store.
 * Restores datasets, overlays, reference state, frontend settings, and viewport.
 */
/** Each track's saved name filter, keyed by track index (the store's trackFilters). */
export function trackFiltersFromList(tracks: TrackListEntry[]): Record<number, string[]> {
  const out: Record<number, string[]> = {};
  for (const track of tracks) {
    if (track.filter_names && track.filter_names.length > 0) out[track.index] = [...track.filter_names];
  }
  return out;
}

export interface ApplyImportedStateResult {
  rejectedRefills?: Record<string, string>;
  malformedFields?: string[];
}

export function applyImportedState(result: Record<string, unknown>, options: HydrateImportOptions = {}): ApplyImportedStateResult {
  const callerResult = result;
  const malformedFields: string[] = [];
  const checkpointMode = Boolean(options.checkpointMode);
  const preservedDarkMode = useBrowserStore.getState().darkMode;
  const preservedUiScale = useBrowserStore.getState().uiScale;
  const preservedBlastDb = useBrowserStore.getState().primer?.configBlastDb ?? null;
  // Effects and synchronous subscribers must see every migration as a restore,
  // including before the imported history replaces the old session's history.
  useBrowserStore.setState({ _lastRestoreTime: Date.now() } as any);
  if (result.frontend && typeof result.frontend === 'object') result = { ...result, frontend: restoreHubOnly(result.frontend as Record<string, unknown>) };
  // 3.2 (hub workspace flag on): the Find panels become the docked hub's tabs (features/hub/hubMigration.ts).
  if (result.frontend && typeof result.frontend === 'object') result = { ...result, frontend: migrateFindIfOn(result.frontend as Record<string, unknown>) };
  // 3.2.1 (not under ?variants_classic=1; the hub flag does not matter): the Insertion lens panels merge into the one
  // Variants panel, and older floating graph and difference state opens there (features/variants/variantsMigration.ts).
  if (result.frontend && typeof result.frontend === 'object') result = { ...result, frontend: migrateVariantsIfOn(result.frontend as Record<string, unknown>) };
  const store = useBrowserStore;
  // Highlights, pins and exclusions belong to the session being left.
  useReadActionsStore.getState().reset();

  // Collect all state updates into a single batch to minimize re-renders
  const batch: Record<string, unknown> = {};

  // Name filters are per track index: the previous session's would land on
  // whichever imported track now has that index.
  batch.showQcFailReads = false;
  // A session without a saved Min footprints keeps uncalled reads hidden: never the open
  // session's "All reads, including uncalled" (its own saved value replaces this below).
  if (useBrowserStore.getState().minFootprints === -1) {
    batch.minFootprints = DEFAULT_MIN_FOOTPRINTS;
    batch.minFootprintsAuto = true;
  }
  batch.minFootprintsBeforeAllReads = DEFAULT_MIN_FOOTPRINTS;
  batch.trackFilters = {};
  // The track cart belongs to the session: one saved before the cart (no
  // catalog/composites) shows its tracks through its panels' legacy track
  // rows, so the previous session's cart must not be re-registered on top.
  batch.catalog = [];
  batch.compositeTracks = [];
  // Choices that belong to a session: one saved before them starts clean
  // (the imported session may reuse loci).
  batch.cooccClusterSelections = [];
  // Highlights belong to the session: one saved before them has none (not the previous session's).
  batch.highlights = [];

  // 1. Set datasets from server response
  if (Array.isArray(result.datasets)) {
    batch.datasets = result.datasets;
    // Even an empty session replaces the datasets: a startup list fetched before it must not put them back.
    bumpDatasetGeneration();
  }
  // Hydrate or reset the Pop-out Tree from session import response, including missing-ID warnings (M8).
  usePopoutTreeStore.getState().resetTree();
  if (result.popout_tree && typeof result.popout_tree === 'object') {
    usePopoutTreeStore.getState().applyServerTree(result.popout_tree as PopoutTreePayload);
  }
  const importRes = result.results as Record<string, unknown> | undefined;
  const treeWarns = Array.isArray(importRes?.popout_tree_warnings)
    ? (importRes!.popout_tree_warnings as unknown[]).map(String).filter(Boolean)
    : [];
  const treeMissing = typeof importRes?.popout_tree_missing_reads === 'number' ? importRes.popout_tree_missing_reads : 0;
  const treeMissingByNode = (importRes?.popout_tree_missing_by_node && typeof importRes.popout_tree_missing_by_node === 'object')
    ? (importRes.popout_tree_missing_by_node as Record<string, import('../features/popoutTree/types').MissingNodeSummary>)
    : {};
  if (treeWarns.length > 0 || treeMissing > 0) {
    usePopoutTreeStore.getState().setImportWarnings({
      warnings: treeWarns,
      totalMissing: treeMissing,
      missingByNode: treeMissingByNode,
    });
  }

  // 2. Set modification overlays
  if (Array.isArray(result.overlays)) {
    batch.modificationOverlays = result.overlays;
  }

  // 3. Set reference genome state
  batch.hasFasta = !!result.has_fasta;
  batch.fastaPath = (result.fasta_path as string) || null;
  batch.currentGenome = (result.current_genome as string) || null;

  // 3b. ALWAYS initialize annotationFiles from authoritative server response & clear annotationOverlays
  // during EVERY replacement, independent of whether frontend supplies annotationSettings (R11-M05)!
  const normalizeAnnotationFile = (raw: any) => ({
    id: String(raw?.id ?? ''),
    path: String(raw?.path ?? ''),
    label: String(raw?.label ?? raw?.id ?? ''),
    active: Boolean(raw?.active),
    datasetIds: Array.isArray(raw?.datasetIds)
      ? raw.datasetIds
      : Array.isArray(raw?.dataset_ids)
        ? raw.dataset_ids
        : [],
    annotationTypes: Array.isArray(raw?.annotationTypes)
      ? raw.annotationTypes
      : Array.isArray(raw?.annotation_types)
        ? raw.annotation_types
        : [],
  });
  if (Array.isArray(result.annotations)) {
    batch.annotationFiles = result.annotations.map(normalizeAnnotationFile);
  } else {
    batch.annotationFiles = [];
  }
  batch.annotationOverlays = {};

  // 4. Apply frontend settings (if present in session)
  const frontend = result.frontend as Record<string, unknown> | undefined;

  // Reset pre-viewport session-owned experiment fields to clean baseline BEFORE applying
  // the incoming session's own pre-viewport values (R10-M05).
  // In checkpointMode, reset EVERY non-preference key in SESSION_PRE_VIEWPORT_KEYS exhaustively!
  {
    const initial = useBrowserStore.getInitialState() as unknown as Record<string, unknown>;
    const resetList: readonly string[] = checkpointMode
      ? SESSION_PRE_VIEWPORT_KEYS.filter(k => !GLOBAL_UI_PREFERENCE_KEYS.has(k))
      : SESSION_PRE_VIEWPORT_EXPERIMENT_RESET_KEYS;
    for (const key of resetList) {
      batch[key] = initial[key];
    }
  }
  // Keys that are safe to set before viewport navigation (UI settings, panels, etc.)
  // Cluster/analysis state must be applied AFTER setViewport to avoid being cleared.
  batch.signalFilters = normalizeSignalFilters(frontend?.signalFilters);
  batch.signalCounts = {};
  if (frontend && typeof frontend === 'object') {
    for (const key of SESSION_PRE_VIEWPORT_KEYS) {
      if (key in frontend) {
        // Never allow an explicit null on panels to overwrite the panels array (R10-H10).
        if (key === 'panels' && !Array.isArray(frontend[key])) continue;
        batch[key] = frontend[key];
      }
    }
    batch.signalFilters = normalizeSignalFilters(batch.signalFilters);
    // The cluster order alternative is the session's: one saved before it existed (3.1.3 and older) had one shared
    // order in mind, so it opens with the default, not the setting left from the session before.
    batch.clusterOrderScope = frontend.clusterOrderScope === 'per-panel' ? 'per-panel' : 'shared';
    if ('highlights' in batch) batch.highlights = normalizeHighlights(batch.highlights);
    // Capture regions keep the reference the session made them on (audit 63 e9): its saved one, else the one the
    // import loaded for it.
    if (Array.isArray(batch.captureRegions)) {
      const savedGenome = typeof frontend.currentGenome === 'string' ? frontend.currentGenome : null;
      const savedFasta = typeof frontend.fastaPath === 'string' ? frontend.fastaPath : null;
      batch.captureRegions = stampReference(batch.captureRegions as CaptureRegion[], savedGenome || savedFasta
        ? { assembly: savedGenome, fasta: savedFasta }
        : { assembly: batch.currentGenome as string | null, fasta: batch.fastaPath as string | null });
    }
    // Motif scoring: the session's; a session from before the p / % toggle restores in relative mode (its threshold).
    if ('motifScoreMode' in frontend) batch.motifScoreMode = normalizeScoreMode(frontend.motifScoreMode);
    else if ('motifThreshold' in frontend) batch.motifScoreMode = 'relative';
    if ('motifPValue' in frontend) batch.motifPValue = clampMotifP(frontend.motifPValue);
    // Plugin packs' settings (stores/storeExtensions.ts).
    for (const ext of storeExtensions()) Object.assign(batch, ext.importSettings?.(frontend) ?? {});
    if ('customMotifs' in frontend) batch.customMotifs = normalizeCustomMotifs(frontend.customMotifs);
    // Find classes' region choice: the session's (older sessions: the default), never the open session's.
    batch.classRegionMode = isClassRegionMode(batch.classRegionMode) ? batch.classRegionMode : DEFAULT_CLASS_REGION_MODE;
    // An open Find classes card drops a region set by hand in the session being replaced.
    try { window.dispatchEvent(new CustomEvent(CLASS_REGION_RESET_EVENT)); } catch { /* no window (tests) */ }
    if ('activeColormap' in batch) {
      batch.activeColormap = migrateColormap(batch.activeColormap as any);
    }
    // A saved Min footprints is the user's unless the session says it was the untouched default.
    // (A saved 0 is "every called read": uncalled reads stay hidden; only -1 shows them.)
    if ('minFootprints' in batch && !('minFootprintsAuto' in batch)) batch.minFootprintsAuto = false;
    // Auto-relax (3.2): older sessions have it on and nothing relaxed, never the open session's.
    batch.minFootprintsRelaxed = normalizeMinFootprintsRelaxed(frontend.minFootprintsRelaxed);
    batch.minFootprintsAutoRelax = frontend.minFootprintsAutoRelax !== false;
    // 3.1.4's cutoff and origin flag, as history restores them (historySlice): the session's cutoff, else the default;
    // an automatic 0 only when the session says so, never the open session's (merge audit 63 Codex r1 #13).
    batch.minFootprintsAutoRelaxMin = typeof frontend.minFootprintsAutoRelaxMin === 'number' && frontend.minFootprintsAutoRelaxMin >= 0
      ? frontend.minFootprintsAutoRelaxMin : 10;
    batch.minFootprintsAutoRelaxed = typeof frontend.minFootprintsAutoRelaxed === 'boolean'
      ? Number(batch.minFootprints ?? useBrowserStore.getState().minFootprints) === 0 && frontend.minFootprintsAutoRelaxed : false;
    // The threshold "All reads, including uncalled" returns to: the session's, never another session's.
    if (!('minFootprintsBeforeAllReads' in frontend)) {
      const saved = Number(batch.minFootprints ?? useBrowserStore.getState().minFootprints);
      batch.minFootprintsBeforeAllReads = saved >= 0 ? saved : DEFAULT_MIN_FOOTPRINTS;
    }
    // Sessions from before the setting existed: its default (on), not the open session's.
    if (!('hideShortEndFootprints' in batch)) batch.hideShortEndFootprints = true;
    // SV display (fb-n9-sv): a session saved before it gets its defaults, not the open session's.
    if (!('svDisplayEnabled' in batch)) batch.svDisplayEnabled = true;
    batch.svMinLen = clampMinSvLen(batch.svMinLen ?? SV_MIN_LEN_DEFAULT);
    batch.svConflictOptions = normalizeSvConflictOptions(batch.svConflictOptions);
    batch.svMinSupport = clampMinSvSupport(batch.svMinSupport ?? SV_MIN_SUPPORT_DEFAULT);
    batch.svMinVaf = clampMinSvVaf(batch.svMinVaf ?? SV_MIN_VAF_DEFAULT);
    if ('clusterFeatureRules' in batch) {
      batch.clusterFeatureRules = normalizeClusterFeatureRules(batch.clusterFeatureRules);
    }
    for (const key of ['mergeMinFraction', 'mergeMaxSimilarity', 'mergeStrategy', 'mergeThresholds'] as const) delete batch[key];
    Object.assign(batch, restoredMergeSettings(frontend));
    // Cluster views (metaprofile channels, map colour / features): the session's, else the defaults.
    batch.clusterViewSettings = normalizeClusterViewSettings(frontend.clusterViewSettings);
    // 3.0.4–3.1.0 sessions also carry `footprintSizeSettings` (the retired Clusters › Footprint sizes tab's): not
    // in SESSION_PRE_VIEWPORT_KEYS, so read past; Plots keeps each plot's own size settings.
    if ('analysisSortRules' in batch) {
      batch.analysisSortRules = normalizeAnalysisSortRules(batch.analysisSortRules);
    }
    if ('analysisFilterRules' in batch) {
      batch.analysisFilterRules = normalizeAnalysisFilterRules(batch.analysisFilterRules);
    }
    if ('enabledModTypes' in batch) {
      batch.enabledModTypes = normalizeLayerToggleMap(batch.enabledModTypes as any) ?? batch.enabledModTypes;
    }
    // Older sessions' `enabledMetaProfiles` is retired and not restored: the default metaprofile
    // (compositeTracks, followActiveLayers absent = follow) follows enabledModTypes.
    if ('cachedLayerTypes' in batch) {
      batch.cachedLayerTypes = normalizeLayerToggleMap(batch.cachedLayerTypes as any) ?? batch.cachedLayerTypes;
    }
    if ('clickTargetLayer' in batch) {
      batch.clickTargetLayer = normalizeAnnotationLayer(batch.clickTargetLayer);
    }
    if ('footprintAnalysisLayer' in batch) {
      batch.footprintAnalysisLayer = normalizeAnnotationLayer(batch.footprintAnalysisLayer);
    }
    if ('coaccSettings' in frontend) {
      applyCoaccSettings(frontend.coaccSettings);
    }
    if ('dafcSettings' in frontend) {
      const dafcState = useDafcStore.getState();
      applyDafcSettings(frontend.dafcSettings, {
        availableResolutions: dafcState.dafcLoaded ? dafcState.dafcResolutions : undefined,
      });
    }
    const annotationSettings = frontend.annotationSettings as Record<string, unknown> | undefined;
    if (annotationSettings && typeof annotationSettings === 'object') {
      // Allowlist strictly portable annotation display keys so untrusted annotationSettings can
      // NEVER overwrite authoritative datasets, reference state, panels, or store actions (R11-H08).
      for (const key of PORTABLE_ANNOTATION_SETTING_KEYS) {
        if (key in annotationSettings) {
          batch[key] = annotationSettings[key];
        }
      }
      const savedAnnotationFiles = annotationSettings.annotationFiles;
      if (!Array.isArray(result.annotations) && Array.isArray(savedAnnotationFiles)) {
        batch.annotationFiles = savedAnnotationFiles.map(normalizeAnnotationFile);
      }
    }

    // Saved regions join the user's (stores/regionCatalogStore.ts); old sessions' bookmarks
    // and saved views become regions once the panels are restored (utils/regionMigration.ts).
    // Checkpoint restore preserves the user's personal region library independently.
    if (frontend.regionCatalogs && !checkpointMode) useRegionCatalogStore.getState().restoreSession(frontend.regionCatalogs);

    const primerState = frontend.primerState as Record<string, unknown> | undefined;
    if (primerState && typeof primerState === 'object') {
      batch.primer = {
        ...store.getState().primer,
        ...primerState,
        designing: false,
        error: null,
      };
    }

    const supplementalUiState = frontend.supplementalUiState as Record<string, unknown> | undefined;
    if (supplementalUiState && typeof supplementalUiState === 'object') {
      if (Array.isArray(supplementalUiState.bookmarks)) batch.bookmarks = supplementalUiState.bookmarks;
      if (Array.isArray(supplementalUiState.selectedPanelIds)) batch.selectedPanelIds = new Set(supplementalUiState.selectedPanelIds);
      if (Array.isArray(supplementalUiState.dismissedPanelTypes)) batch.dismissedPanelTypes = new Set(supplementalUiState.dismissedPanelTypes.map((t: string) => canonicalPanelType(t)));
      // The settings page shown (older sessions: the accordion's open sections, the first one).
      const activeSection = coerceSidebarSection(supplementalUiState.activeSection) ?? coerceSidebarSection(supplementalUiState.openSections);
      if (activeSection) batch.activeSection = activeSection;
    }

    // Primer config (BLAST DB, saved primers): on top of the full primer state
    // restored above (sessions have both); on its own for older sessions. A
    // saved null BLAST DB means none, not "keep the current one" (except in
    // checkpoint mode, where machine-wide BLAST DB preference is preserved).
    if ('primerConfigBlastDb' in frontend || frontend.primerSavedPrimers) {
      const base = batch.primer ?? store.getState().primer;
      batch.primer = {
        ...base,
        ...(checkpointMode
          ? { configBlastDb: preservedBlastDb }
          : ('primerConfigBlastDb' in frontend ? { configBlastDb: (frontend.primerConfigBlastDb as string | null) ?? null } : {})),
        ...(Array.isArray(frontend.primerSavedPrimers) ? { savedPrimers: frontend.primerSavedPrimers as any[] } : {}),
      };
      if (!checkpointMode && frontend.primerConfigBlastDb) {
        try { localStorage.setItem('fiberhmm_blast_db', frontend.primerConfigBlastDb as string); } catch { /* storage unavailable */ }
      }
    } else if (checkpointMode && batch.primer && typeof batch.primer === 'object') {
      batch.primer = { ...(batch.primer as Record<string, unknown>), configBlastDb: preservedBlastDb };
    }

    // 5. Sync darkMode to localStorage (checkpoint restore preserves machine-wide theme and UI scale).
    if (checkpointMode) {
      batch.darkMode = preservedDarkMode;
      batch.uiScale = preservedUiScale;
      delete batch.publicMode;
    } else if ('darkMode' in frontend) {
      localStorage.setItem('fiberhmm_darkmode', String(frontend.darkMode));
    }
  }

  // Apply pre-viewport state (datasets, panels, UI settings).
  // collapsedRows lives in preViewportKeys but is a Set in the store —
  // run the same array→Set conversion before setState, otherwise components
  // like TrackContainer that call `collapsedRows.has(...)` crash on import.
  if (Object.keys(batch).length > 0) {
    deserializeSets(batch);
    if (Array.isArray(batch.panels)) {
      // A plugin pack this build doesn't have: its panels, rows and panel fields are left out, and the panels of the
      // datasets the server skipped for it; the full view and the selection keep only panels still there.
      const skipped = ((result.results ?? {}) as { datasets_skipped?: { id?: unknown }[] }).datasets_skipped;
      const fit = withoutMissingPackState(
        { panels: batch.panels, fullViewPanelId: (batch.fullViewPanelId as string | null | undefined) ?? null, packs: frontend?.packs },
        { skippedDatasetIds: Array.isArray(skipped) ? skipped.map(d => String(d?.id ?? '')).filter(Boolean) : [] },
      );
      if (fit.panels !== batch.panels) {
        const kept = new Set((fit.panels as PanelConfig[]).map(p => p.id));
        batch.panels = fit.panels;
        if ('fullViewPanelId' in batch) batch.fullViewPanelId = fit.fullViewPanelId;
        if (batch.selectedPanelIds instanceof Set) batch.selectedPanelIds = new Set([...batch.selectedPanelIds].filter(id => kept.has(id as string)));
      }
      batch.panels = migrateSitePanels(migratePanelAliases(batch.panels as PanelConfig[]));
      // Rows added since the save (SV, coverage); the retired SV collapse becomes a small SV row.
      batch.panels = migratePanelTracks(batch.panels as PanelConfig[], (frontend as { svTrackCollapsed?: unknown } | undefined)?.svTrackCollapsed === true);
      // Saved before "Each panel navigates" existed: linked (as it opened then).
      if (batch.navigationMode !== 'perPanel' && batch.navigationMode !== 'linked') {
        batch.navigationMode = (batch.panels as PanelConfig[]).some(p => p?.navOwn) ? 'perPanel' : 'linked';
      }
    }
    store.setState(batch as any);
  }
  // Imported clusters belong to the imported view: don't re-derive them there.
  const frontendState = (result.frontend ?? {}) as Record<string, unknown>;
  if (typeof frontendState.chrom === 'string' && frontendState.clusterAssignments) {
    store.setState({ restoredClusterViewport: {
      chrom: frontendState.chrom, start: Number(frontendState.start), end: Number(frontendState.end),
    } } as any);
  }

  // 6. Navigate to viewport (triggers data fetching — also clears cluster state)
  const viewport = result.viewport as { chrom?: string; start?: number; end?: number } | undefined;
  // A meta-locus: re-open its pool (the server's cache makes it ready at once) and set the saved working set; the
  // view below already sits on its contig, whose reads come once the pool answers.
  {
    const savedMeta = frontend && typeof frontend === 'object' ? (frontend as Record<string, unknown>).metaLocus : undefined;
    void restoreMetaLocusSession(savedMeta, isMetaChrom(viewport?.chrom));
  }
  if (viewport && viewport.chrom != null && viewport.start != null && viewport.end != null) {
    // The restored panels already sit at their saved sites: moving the main
    // view there must not move locked ones along with it.
    withSiteLockSuppressed(() => store.getState().setViewport(viewport.chrom!, viewport.start!, viewport.end!));
  } else {
    // An incoming replacement without viewport coordinates must reset previous coordinates to the
    // clean baseline so browser and backend never retain stale coordinates from the replaced session (R8-M04).
    const initial = useBrowserStore.getInitialState();
    store.setState({
      chrom: initial.chrom,
      start: initial.start,
      end: initial.end,
      restoredClusterViewport: null,
    } as any);
  }

  // 7. Apply cluster/analysis state AFTER setViewport so it doesn't get wiped.
  // First drop the previous session's: navigating to an overlapping view keeps
  // clusters and filters, and a session without them (or without frontend state
  // at all) must not inherit them.
  {
    const initial = useBrowserStore.getInitialState() as unknown as Record<string, unknown>;
    const reset: Record<string, unknown> = {};
    for (const key of SESSION_OWNED_ANALYSIS_KEYS) reset[key] = initial[key];
    // Pinned motifs are a preference: a session's own list wins, one without keeps the local list.
    if (frontend && typeof frontend === 'object' && frontend.pinnedMotifs) reset.pinnedMotifs = normalizePinnedMotifs(frontend.pinnedMotifs);
    // Plugin packs' session state: the session's own, or their reset for a session without it.
    for (const ext of storeExtensions()) Object.assign(reset, ext.importSession?.(frontend && typeof frontend === 'object' ? frontend : undefined, store.getState()) ?? {});
    // The session's Plots Gallery, or none for a session without one.
    restoreGallery(frontend && typeof frontend === 'object' ? frontend.plotsGallery : undefined);
    store.setState(reset as any);
  }
  if (frontend && typeof frontend === 'object') {
    const postBatch: Record<string, unknown> = {};
    for (const key of SESSION_POST_VIEWPORT_KEYS) {
      if (key in frontend) {
        postBatch[key] = frontend[key];
      }
    }
    if ('footprintGroups' in postBatch) {
      postBatch.footprintGroups = normalizeFootprintGroups(postBatch.footprintGroups);
    }
    if ('transcriptionStateFilters' in postBatch) {
      postBatch.transcriptionStateFilters = normalizeTranscriptionStateFilters(postBatch.transcriptionStateFilters);
    }
    if ('clusterMergeLog' in postBatch) postBatch.clusterMergeLog = normalizeMergeLog(postBatch.clusterMergeLog);
    postBatch.svCarrierEvidence = normalizeSvCarrierEvidence(postBatch.svCarrierEvidence);
    postBatch.svSplits = normalizeSvSplits(legacySplitDefinitions(frontend));
    const differences = restoreDifferencesSession(frontend);
    postBatch.differencesSession = differences;
    Object.assign(postBatch, restoreHistoricalMembership({ ...postBatch, datasets: store.getState().datasets, panels: store.getState().panels }, differences));
    if (postBatch.svSplits) {
      for (const [key, def] of Object.entries(postBatch.svSplits as Record<string, { frozenImport?: boolean }>)) {
        if (!frontend.differencesSession || differences.targets[key]?.frozen) def.frozenImport = true;
      }
    }
    if ('clusterGroupLabels' in postBatch) postBatch.clusterGroupLabels = normalizeClusterGroupLabels(postBatch.clusterGroupLabels);
    if ('selectedFeatures' in postBatch) postBatch.selectedFeatures = normalizeFeatureRefs(postBatch.selectedFeatures);
    // Navigation also reset the dismissed analysis panels restored above.
    if (batch.dismissedPanelTypes) postBatch.dismissedPanelTypes = batch.dismissedPanelTypes;

    // Deserialize Set-typed fields (arrays in JSON → Sets in store)
    deserializeSets(postBatch);
    if (postBatch.peaksByRule) {
      Object.assign(postBatch, validateMatchedState({ ...postBatch, peakRules: postBatch.peakRules ?? store.getState().peakRules } as any));
    }

    if (Object.keys(postBatch).length > 0) {
      store.setState(postBatch as any);
    }
    // Reads hidden with "Exclude selected" and pinned reads (kept in the read actions store).
    applyExcludedReads(frontend.excludedReadIds);
    // Pinned reads and notebook read filter/order belong to the experiment's displayed cohort.
    applyPinnedReads(frontend.pinnedReadIds);
    // Validate notebook read filter/order strictly against Record<string, string[]> wire schema
    // instead of installing scalars or silently coercing malformed top-level values (R13-H17)!
    const parseNotebookReadMap = (raw: unknown, fieldName: string): Record<string, string[]> => {
      if (raw === undefined || raw === null) return {};
      if (typeof raw !== 'object' || Array.isArray(raw)) {
        malformedFields.push(fieldName);
        return {};
      }
      const out: Record<string, string[]> = {};
      for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
        if (!Array.isArray(v) || v.some(item => typeof item !== 'string')) {
          malformedFields.push(`${fieldName}.${k}`);
          continue;
        }
        out[k] = [...v];
      }
      return out;
    };
    const savedNbFilter = parseNotebookReadMap(frontend.jupyterReadFilter, 'jupyterReadFilter');
    const savedNbOrder = parseNotebookReadMap(frontend.jupyterReadOrder, 'jupyterReadOrder');
    store.getState().setJupyterReadFilter(savedNbFilter);
    store.getState().setJupyterReadOrder(savedNbOrder);
  } else {
    store.getState().setJupyterReadFilter({});
    store.getState().setJupyterReadOrder({});
  }

  // Adopt server-confirmed read settings before validating/hydrating saved refills so sync hooks
  // do not write stale values back or bump the quality-filter revision unexpectedly.
  if (result.read_settings && typeof result.read_settings === 'object') {
    adoptRestoredReadSettings(result.read_settings as ServerReadSettings);
  }

  // 8. Backward compat: panels with OMITTED contentType default to 'dataset'; explicit null/false/"" are malformed (R20-M05)
  if (frontend && 'panels' in frontend && Array.isArray(frontend.panels)) {
    const rawPanelsInput = frontend.panels as unknown[];
    rawPanelsInput.forEach((rawP, idx) => {
      if (rawP && typeof rawP === 'object' && Object.prototype.hasOwnProperty.call(rawP, 'contentType')) {
        const ct = (rawP as Record<string, unknown>).contentType;
        if (ct !== undefined && (typeof ct !== 'string' || !ct.trim())) {
          malformedFields.push(`panels[${idx}].contentType`);
        }
      }
    });
    // The panels as restored above (with earlier migrations), not the raw file.
    const panels = store.getState().panels as any[];
    const needsMigration = panels.some((p: any) => p && (!Object.prototype.hasOwnProperty.call(p, 'contentType') || p.contentType === undefined));
    if (needsMigration) {
      store.setState({
        panels: panels.map((p: any) => {
          if (!p) return p;
          const omitted = !Object.prototype.hasOwnProperty.call(p, 'contentType') || p.contentType === undefined;
          return {
            ...p,
            contentType: omitted ? 'dataset' : p.contentType,
            datasetId: p.datasetId ?? null,
          };
        }),
      } as any);
    }
  }

  // 8b. Migration: collapsed analysis panels → remove (strip redesign: no minimize for analysis panels)
  {
    const rawPanels = store.getState().panels;
    const currentPanels = Array.isArray(rawPanels) ? rawPanels : [];
    const migratedPanels = currentPanels.filter((p: any) => p && (p.contentType === 'dataset' || !p.collapsed));
    if (!Array.isArray(rawPanels) || migratedPanels.length !== currentPanels.length) {
      store.setState({ panels: migratedPanels } as any);
    }
  }

  // 8c. Migration: layoutPosition → layoutRow (old sessions used 'row'/'column' strings)
  {
    const currentPanels = store.getState().panels;
    const needsRowMigration = currentPanels.some((p: any) => p.layoutRow === undefined);
    if (needsRowMigration) {
      store.setState({
        panels: currentPanels.map((p: any) => ({
          ...p,
          layoutRow: p.layoutRow ?? (p.layoutPosition === 'column' ? 1 : 0),
        })),
      } as any);
    }
  }

  // 9. Backward compat: if no panels in session, auto-create from datasets
  if (!frontend || !('panels' in frontend) || !Array.isArray(frontend.panels) || frontend.panels.length === 0) {
    // The previous session's panels (and what points at them) don't carry
    // over: default panels for the imported datasets replace them.
    store.setState({
      panels: [],
      selectedDatasets: new Set<string>(),
      selectedPanelIds: new Set<string>(),
      fullViewPanelId: null,
      collapsedRows: new Set<number>(),
    } as any);
    store.getState().initPanelsFromDatasets();
  }

  // 9b. Restore completed cluster refill results (persisted separately from fit-only assignments)
  // after panels, viewport, focus, exclusions and read settings are in place, so reopening does
  // not trigger a duplicate refill pass while turning refill off still returns the original fit.
  let rejectedRefillsOut: Record<string, string> | undefined;
  if (frontend && typeof frontend === 'object' && frontend.savedClusterRefills) {
    const restoredRefill = restoreSavedClusterRefills(
      frontend.savedClusterRefills,
      store.getState(),
      useReadActionsStore.getState().excludedReadIds as HiddenReads,
    );
    if (restoredRefill.restoredKeys.length > 0) {
      store.setState({
        clusterAssignments: restoredRefill.clusterAssignments,
        clusterRefillInfo: restoredRefill.clusterRefillInfo,
        clusterLabelSpace: restoredRefill.clusterLabelSpace,
      } as any);
    }
    if (Object.keys(restoredRefill.rejectedKeys).length > 0) {
      rejectedRefillsOut = restoredRefill.rejectedKeys;
      (result as Record<string, unknown>)._rejectedRefills = restoredRefill.rejectedKeys;
      (callerResult as Record<string, unknown>)._rejectedRefills = restoredRefill.rejectedKeys;
    }
  }

  // 10. The imported session's own history replaces the previous session's
  // (undo must never restore another session's state), empty if it has none:
  // also a session without frontend state at all (a backend-only or older file).
  {
    const historySnapshots = frontend && Array.isArray(frontend.historySnapshots)
      ? normalizeImportedHistorySnapshots(frontend.historySnapshots)
      : [];
    if (frontend && historySnapshots.length > 0) {
      const rawPointer = typeof frontend.historyPointer === 'number'
        ? frontend.historyPointer
        : historySnapshots.length - 1;
      const pointer = Math.max(0, Math.min(historySnapshots.length - 1, rawPointer));
      store.setState({
        _historyStack: historySnapshots,
        _historyPointer: pointer,
      } as any);
    } else {
      store.setState({ _historyStack: [], _historyPointer: -1 } as any);
    }
  }

  // 11. Migration: old sessions with customPeaks but no peakRules
  if (frontend && typeof frontend === 'object') {
    const hasPeakRules = 'peakRules' in frontend && Array.isArray(frontend.peakRules);
    const hasOldCustomPeaks = 'customPeaks' in frontend && Array.isArray(frontend.customPeaks) && (frontend.customPeaks as any[]).length > 0;
    if (!hasPeakRules && hasOldCustomPeaks) {
      // Migrate old customPeaks into peaksByRule for the default custom rule
      store.setState({
        peaksByRule: { 'default-custom': frontend.customPeaks as any },
      } as any);
    }
    // Migrate peakSettings thresholds to default accessibility rule
    if (!hasPeakRules && frontend.peakSettings) {
      const ps = frontend.peakSettings as any;
      const state = store.getState();
      const accessibilityRule = state.peakRules.find((r: any) => r.source === 'accessibility');
      if (accessibilityRule) {
        store.setState({
          peakRules: state.peakRules.map((r: any) =>
            r.id === accessibilityRule.id
              ? {
                  ...r,
                  smoothWidth: ps.smoothWidth ?? r.smoothWidth,
                  thresholds: [
                    ps.thresholdStrong ?? r.thresholds[0],
                    ps.thresholdMedium ?? r.thresholds[1],
                    ps.thresholdWeak ?? r.thresholds[2],
                    ps.thresholdRare ?? r.thresholds[3],
                  ],
                }
              : r
          ),
        } as any);
      }
    }
  }
  store.setState(migrateHubSession(store.getState()));
  resetLegacyRuns();
  resetGraphHub();
  adoptLegacyRuns((result.results as { hub_legacy?: unknown } | undefined)?.hub_legacy);
  // Restored geometry is not the current viewport's geometry. Refresh even
  // when chromosome/coordinates did not change, and discard stale Fit scroll.
  store.setState(state => ({
    refreshGeneration: state.refreshGeneration + 1,
    ...(state.readDisplayMode !== 'all' ? { readScrollOffsets: {} } : {}),
  }));
  // The session's Projection map, signed with the inputs just restored (the bump above changed the refresh counter).
  {
    const restored = store.getState();
    if (restored.readProjection) {
      store.setState({ readProjection: restoreSavedProjection(restored.readProjection, {}, restored) } as any);
    }
  }
  if (malformedFields.length > 0) {
    (result as Record<string, unknown>)._malformedFields = malformedFields;
    (callerResult as Record<string, unknown>)._malformedFields = malformedFields;
  }
  return {
    rejectedRefills: rejectedRefillsOut,
    ...(malformedFields.length > 0 ? { malformedFields } : {}),
  };
}

function normalizeImportedHistorySnapshots(value: unknown): Snapshot[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((snapshot): snapshot is Record<string, unknown> => (
      !!snapshot &&
      typeof snapshot === 'object' &&
      !!(snapshot as Record<string, unknown>).state &&
      typeof (snapshot as Record<string, unknown>).state === 'object'
    ))
    .map((snapshot, index) => ({
      label: typeof snapshot.label === 'string' ? snapshot.label : `Imported snapshot ${index + 1}`,
      timestamp: typeof snapshot.timestamp === 'number' ? snapshot.timestamp : Date.now(),
      state: migratePeakSnapshot(snapshot.state as Record<string, unknown>) as unknown as Snapshot['state'],
      kind: snapshot.kind as Snapshot['kind'],
      coalesceKey: typeof snapshot.coalesceKey === 'string' ? snapshot.coalesceKey : undefined,
      // A step that closed datasets keeps where they came from, so Undo can reopen them.
      ...(normalizeClosedDatasets(snapshot.closedDatasets)),
    }));
}

function normalizeClosedDatasets(value: unknown): { closedDatasets?: SerializedDataset[] } {
  if (!Array.isArray(value)) return {};
  const closed = value.filter((d): d is SerializedDataset => (
    !!d && typeof d === 'object' &&
    typeof (d as SerializedDataset).id === 'string' &&
    typeof (d as SerializedDataset).label === 'string' &&
    Array.isArray((d as SerializedDataset).paths) &&
    (d as SerializedDataset).paths.length > 0 &&
    (d as SerializedDataset).paths.every(p => typeof p === 'string')
  ));
  return closed.length ? { closedDatasets: closed } : {};
}
