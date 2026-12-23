import { idSetHas, recordKey } from '../utils/recordKeys';
import {
  autoJumpAllowed,
  beginStartupHydration,
  endStartupHydration,
  startupDatasetsGuard,
  urlChoseViewport,
  viewportMoveGeneration,
} from '../utils/startupDatasets';
import { adoptLinearSources } from '../features/graphPanel/linearSources';
import { activeProgressiveRun, analysisInputsStillCurrent, beginProgressiveAnalysis, cancelProgressiveAnalysis, isClusteringBusy, setClusteringBusy, useAnalysisProgress, warmRun, displayedScope, needsDisplayPreview } from '../utils/progressiveAnalysis';
import { AnalysisProgressLine } from './controls/AnalysisProgressLine';
import { useLiveJobs } from '../stores/liveJobsStore';
import { scanEquivalentRegions, scanUnsharedRegions } from '../utils/equivalentScanning';
import { peakScanScope } from '../utils/peakScanScope';
import { waitForViewIdle } from '../utils/viewIdle';
import { AUTO_SCAN_BUDGET_MS, armScanBudget, scanStoppedNote } from '../utils/scanBudget';
import { beginRenderWork, RENDER_SCAN_PAINT_WAIT_MS } from '../utils/renderWork';
import { clusterBasisRunner } from '../utils/clusterRunExtensions';
import { clusterRunReporter } from '../utils/clusterRunReporter';
import { hasOrdinaryPeakSelection, isScannedRule } from '../utils/matchedRegions';
import { linkChoseViewport } from '../utils/sessionLinks';
import { registerClusterRunner, registerScanRunner, type UiClusterOptions } from '../utils/clusterRunner';
import { invalidateFilterRequests, isCurrentFilterRequest, nextFilterRequest } from '../utils/filterRequests';
import { alignWindowPeaks, otherLocusWindows } from '../utils/locusPeaks';
import { captureRunViews, clusterRequestLocus, runViewsStillCurrent } from '../utils/panelRunScope';
import { serverScanSource } from '../utils/peakScanSources';
import { useEffect, useCallback, useState, useRef, useMemo, lazy, Suspense } from 'react';
import { useWorkspaceStore } from '../features/plots/workspace';

const PlotsWorkspace = lazy(() => import('../features/plots/PlotsWorkspace').then(m => ({ default: m.PlotsWorkspace })));
const HubWorkspace = lazy(() => import('../features/plots/HubWorkspace').then(m => ({ default: m.HubWorkspace })));
import { useBrowserStore, getTargetDatasetIds, getStateKeyMap } from '../stores/browserStore';
import type { ErrorAction } from '../stores/viewportSlice';
import { useShallow } from 'zustand/react/shallow';
import { CrashRecoveryBanner } from './controls/CrashRecoveryBanner';
import { GenomeMismatchBanner } from './controls/GenomeMismatchBanner';
import { ReferenceNotices } from './controls/ReferenceNotices';
import { PreviewSessionPrompt } from './controls/PreviewSessionPrompt';
import { DafRunHost } from './controls/daf-run/DafRunHost';
import { LibraryHost } from './controls/library/LibraryHost';
import { RegionsHost } from './controls/regions/RegionsHost';
import { useAutoSave } from '../hooks/useAutoSave';
import { useSettingsHistory } from '../hooks/useSettingsHistory';
import { useSessionLog } from '../hooks/useSessionLog';
import { loadAutoSave } from '../stores/historyStorage';
import { getTracks, getTrackData, type TrackListEntry } from '../api/tracks';
import { fetchApiResponse } from '../api/sharedFetch';
import { useDafcStore } from '../stores/dafcStore';
import { scanPeaks } from '../api/peaks';
import { clusterAllReads, commitStagedClusterFits, checkCommittedStagedFits, finalizeCommittedStagedFits, rollbackCommittedStagedFits, assignToClusters, publishAcceptedDynamicAssignments } from '../api/clustering';
import { displayDisablesSampling, dynamicFitCohortKey } from '../utils/dynamicClusterCohort';
import { matchesExactId, panelDisplayScope, scopeDigestOf } from '../utils/panelDisplayScope';
import { CANONICAL_CLUSTER_METHODS, carryPreviewClusterState, matchRefinedLabels, refitTakesPreviewNumbers, relabelClusterResponse } from '../utils/clusterLabelMatch';
import { adoptClusterFit } from '../utils/adoptClusterFit';
import { fitSignature, modelAfterMatch, referenceForRun } from '../utils/referenceFitMatch';
import { useReadActionsStore } from '../stores/readActionsStore';
import { projectionMapAssignments, projectionMapReadIds } from '../utils/panelDisplayScope';
import { performanceSamplingNote } from '../utils/performanceProfile';
import { mergeClusterOrder, oneLabelSpace, pooledClusterOrderInformative as pooledOrderInformative, pooledClusterOrders } from '../utils/clusterOrder';
import { dominantLabelSpace, labelSpaceOf, modelReassignmentKeys, newLabelSpace, sharedSortOrders } from '../stores/sharedClusterOrder';
import { clusterReferenceScope, clusterRunLabel, restoredClusteringState, savedClusterStateForPanels } from '../stores/clusterSlice';
import { fitIdentity, fittedOnlyAssignments } from '../features/clusterRefill/clusterRefill';
import { panelGenomeLabel, usePanelGenomeStore } from '../stores/panelGenomeStore';
import { getDatasets } from '../api/datasets';
import { getStatus } from '../api/status';
import { filterReadsByAnalysisRule, sortReads, autozoom } from '../api/readOperations';
import { getChromosomes } from '../api/reference';
import { detectSignalPeaks, getAnnotationProfile } from '../api/annotations';
import { syncPrimerConfigFromStorage } from '../utils/primerConfigSync';
import { SmartSearchInput } from './controls/SmartSearchInput';
import { ViewToggles, ZoomControls } from './controls/ZoomControls';
import { ClusterPanel } from './controls/ClusterPanel';
import { RunResultLines } from './controls/RunResultLines';
import { useChromeZoom } from './controls/ToolbarGroups';
import { NavBar } from './controls/NavBar';
import { Sidebar } from './controls/Sidebar';
import { TrackContainer } from './tracks/TrackContainer';
import { ExportPanel } from './ExportPanel';
import { ExportDataDialog } from './ExportDataDialog';
import { GenomeOverview } from './GenomeOverview';
import { ChromSelector } from './controls/ChromSelector';
import { MetaLocusDialog } from '../features/metaLocus/MetaLocusDialog';
import { MetaLocusControls, MetaLocusProgressStrip } from '../features/metaLocus/MetaLocusBar';
import { SessionExpiredBanner } from './controls/SessionExpiredBanner';
import { isMetaChrom } from '../features/metaLocus/metaChrom';
import { refillOwnsPanel, refillRequestKey, useClusterRefill, withoutRefilledPanels } from '../features/clusterRefill/useClusterRefill';
import { refillPendingKeys, sortWaitInvalidated, waitForRefill } from '../features/clusterRefill/awaitRefill';
import { watchRefillLandings } from '../features/clusterRefill/sortWarm';
import type { HiddenReads } from '../utils/panelDisplayScope';
import { HistoryQuickControls } from './controls/HistoryQuickControls';
import { CheckpointToolbarButton } from '../features/checkpoints/CheckpointToolbarButton';
import { CheckpointDrawer } from '../features/checkpoints/CheckpointDrawer';
import { guardDestructiveActionWithContext } from '../features/checkpoints/autoCheckpoint';
import { releaseProtectionToken } from '../api/checkpoints';
import {
  adoptInitialWorkspaceGeneration,
  observeWorkspaceGeneration,
} from '../features/checkpoints/workspaceGeneration';
import { BarChart, X } from './ui/Icons';
import { useKeyboardShortcuts } from '../hooks/useKeyboardShortcuts';
import { useAppCommand } from '../hooks/useAppCommand';
import { useUrlSync } from '../hooks/useUrlSync';
import { useUrlPanel } from '../hooks/useUrlPanel';
import { useJupyterPolling } from '../hooks/useJupyterPolling';
import { useCheckpointBridge } from '../hooks/useCheckpointBridge';
import { useDafcPolling } from '../hooks/useDafcPolling';
import { useDafcStatusBootstrap } from '../hooks/useDafcStatusBootstrap';
import { useBrowserDataFetch } from '../hooks/useBrowserDataFetch';
import { useDragAndDrop } from '../hooks/useDragAndDrop';
import { useAnnotationFetch } from '../hooks/useAnnotationFetch';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { beginRun, setRunResult } from '../stores/runResultStore';
import { formatShare } from '../utils/denominators';
import { foldedInShownGraph } from '../stores/graphMembership';
import { extendedPeakScan } from '../utils/peakScanExtensions';
import { dynamicReassignWindows, dynamicResultKeys, clusterRunHeadline, clusterRunPlan, clusterWindows as sharedClusterWindows, panelTargetLabel, selectedClusterPeakRegions, wholeViewRegion, type ClusterWindow } from '../utils/clusterTargets';
import { splitShowsAll } from '../utils/splitLocus';
import { resolveSplitPanels } from '../utils/splitPanels';
import { SplitPanelsDialogHost } from './controls/SplitPanelsDialog';
import { usePopoutFollow } from '../features/clusterPopout/usePopoutFollow';
import { PopOutPicker } from '../features/clusterPopout/PopOutPicker';
import { clusterSelectedFeatures, featurePeakRegions, featuresInView } from '../utils/featureClustering';
import { KeyboardShortcutsModal } from './controls/KeyboardShortcutsModal';
import { CommandPaletteHost } from './controls/CommandPalette';
import { CopilotQuickBubbleHost } from './controls/CopilotQuickBubble';
import { ServerFileBrowserHost } from './controls/files/ServerFileBrowser';
import { FRONTEND_DIAGNOSTICS } from '../utils/diagnostics';
import { onlyDerivedHistoryChange, sameHistoryState, seedHistoryBaseline, serializeState, type SerializedState } from '../stores/historySlice';
import { CLUSTER_RULE_MODE_PREFIX, type AnalysisFilterRule, type AnalysisSortRule, type ClusterFeatureRuleTerm, type PeakMode, type TranscriptionStateRuleKind } from '../types';
import { analysisFilterLabel, analysisRuleTermProblem, filterRuleRequestFields, intersectWithCurrentFilter, normalizeAnalysisRuleScope, normalizeTranscriptionStateRuleKind, resolveClusterRuleRegions, sortRuleRequestFields, type FeatureHubRequest } from '../utils/analysisRules';
import { filterRegionGroups, groupStillShown } from '../utils/filterScopes';
import { logPerfTiming, nowMs } from '../utils/perfDebug';
import { clusterBranchDynamicScopeKey, isClusterBranchAtViewport } from '../utils/clusterBranches';
import { drawsNotebookOrder, liftHapsForRound, resolveSortRequestScope, selectedPeakWindowsForSort, sortRounds, sortViewGroups, mergeScopedSortOrder, mergeScopedReadOrder, sortStateStillCurrent, sortMovesVisibleReads, displayedSortScope, displayedAssignments, datasetPathKeepsHiddenReads } from '../utils/sortScope';
import { clusterChartRunPeaks } from './controls/cluster-detail/clusterChartScope';
import { sameChrom } from '../utils/chromAliases';
import { formatCoordinates } from '../utils/coordinates';
import { isCurrentSortRequest, nextSortRequest } from '../utils/sortRequests';
import { installRenderFigureBridge } from '../utils/renderFigureBridge';
import { useQualityFilterSync } from '../hooks/useQualityFilterSync';
import { useLegacyLayerInferenceSync, useReadEndFootprintsSync, useReadSettingsWatch } from '../hooks/useReadSettingsSync';
import { SessionRestoreHost } from './controls/sidebar/file/SessionRestoreHost';
import { ConnectClusterHost } from './controls/sidebar/file/ConnectClusterDialog';
import { isLabServerPage } from '../utils/labServer';
import { useLiveFigureState } from '../hooks/useLiveFigureState';
import { useRecentTracksSync } from '../hooks/useRecentTracksSync';
import { useTourTabAutostart } from '../hooks/useTourTabAutostart';
import { SandboxBanner } from './controls/SandboxBanner';
import { NavigationModeToggle, PER_PANEL_NAV_REASON } from './controls/NavigationModeToggle';
import { isMainViewPanel } from '../utils/panelNavigation';
import { usePanelGenomeSync } from '../hooks/usePanelGenomeSync';
import { BrowserHosts } from '../plugins/browserHosts';
import { panelTraits } from '../utils/panelExtensions';
import { isSandboxPage, isWorkspacePage } from '../utils/sandbox';
import { qualityGatesPayload } from '../utils/ruleMatching';
import { nucConditionsPayload, ruleTermPayload, type RuleTermPayload } from '../actions/ruleTermPayload';
import { useActivityFlag, useActivityMirrors } from '../hooks/useActivityMirrors';
import { useServerActivity } from '../hooks/useServerActivity';
import { useStartupStore } from '../stores/startupStore';
import { StartupOverlay } from './StartupOverlay';
import { formatRequestError } from '../utils/networkError';
import { trackActivity } from '../stores/activityStore';

const DEBUG = FRONTEND_DIAGNOSTICS;

// Reads that fall outside a subcluster (or overlap no clustering peak) go to the
// "Unassigned" dead bucket rather than vanishing from the assignment map.
const UNASSIGNED_CLUSTER_ID = -1;

function branchReadIdsForDatasets(
  branch: { parentId: string | null; assignments: Record<string, Record<string, number>>; readScope?: Record<string, string[]> } | null | undefined,
  datasetIds: string[],
  keyMap: Record<string, string[]>,
): Record<string, string[]> | undefined {
  if (!branch?.parentId) return undefined;
  const scoped: Record<string, string[]> = {};
  for (const dsId of datasetIds) {
    const ids = new Set<string>();
    for (const sk of keyMap[dsId] ?? [dsId]) {
      const scopedIds = branch.readScope?.[sk] ?? Object.keys(branch.assignments[sk] ?? {});
      for (const readId of scopedIds) {
        ids.add(readId);
      }
    }
    scoped[dsId] = [...ids];
  }
  return scoped;
}

function branchReadScopeForStateKeys(
  readIdsByDataset: Record<string, string[]>,
  keyMap: Record<string, string[]>,
): Record<string, string[]> {
  const scope: Record<string, string[]> = {};
  for (const [dsId, ids] of Object.entries(readIdsByDataset)) {
    for (const sk of keyMap[dsId] ?? [dsId]) {
      scope[sk] = [...ids];
    }
  }
  return scope;
}

/** The red error banner under the toolbar: the message, an optional action button (e.g. Retry) and Dismiss. */
export function ErrorBanner({ error, action, onDismiss }: { error: string; action: ErrorAction | null; onDismiss: () => void }) {
  return (
    <div className="flex items-start gap-3 border-b border-red-300 bg-red-100 px-4 py-2 text-sm text-red-700 dark:border-red-800 dark:bg-red-900/30 dark:text-red-300">
      <div className="min-w-0 flex-1 whitespace-pre-line">{error}</div>
      {action && (
        <button
          type="button"
          data-testid="error-banner-retry"
          // Dismiss first: the action may set a new error of its own.
          onClick={() => { onDismiss(); action.run(); }}
          className="shrink-0 rounded border border-red-300 px-2 py-0.5 text-xs font-medium text-red-700 hover:bg-red-200/60 dark:border-red-700 dark:text-red-200 dark:hover:bg-red-950/40"
        >
          {action.label}
        </button>
      )}
      <button
        type="button"
        onClick={onDismiss}
        className="shrink-0 rounded p-0.5 text-red-500 hover:bg-red-200/60 dark:text-red-300 dark:hover:bg-red-950/40"
        aria-label="Dismiss error"
      >
        <X size={15} />
      </button>
    </div>
  );
}

export function Browser() {
  // The UI size, held down for the top bar and toolbar while it would leave the reads too little room (audit H5).
  const chromeZoom = useChromeZoom();
  const isRenderMode = typeof window !== 'undefined' && window.__FIBERBROWSER_RENDER_MODE;
  // Grouped Zustand selectors — reduces listener count from ~33 to 3
  // Group 1: Viewport + data (changes on navigation)
  const {
    chrom, start, end, datasets,
    loading, error, spanningOnly, downsampleCount, showGenomeOverview,
    peakRules, peaksByRule, peaksLocked, publicMode, setBrowserError, errorAction,
  } = useBrowserStore(useShallow(s => ({
    chrom: s.chrom, start: s.start, end: s.end, datasets: s.datasets,
    loading: s.loading, error: s.error, errorAction: s.errorAction, spanningOnly: s.spanningOnly,
    downsampleCount: s.downsampleCount, showGenomeOverview: s.showGenomeOverview,
    peakRules: s.peakRules, peaksByRule: s.peaksByRule, peaksLocked: s.peaksLocked, publicMode: s.publicMode,
    setBrowserError: s.setError,
  })));
  const perPanelNavigation = useBrowserStore(s => s.navigationMode === 'perPanel');
  usePanelGenomeSync();

  // Group 2: Cluster + analysis state
  const {
    clusterAssignments, clusterPatterns, clusterCentroids, clusterPeakWidths, clusterMetricCohort, clusterPeakRegions, clusterFeatureRules, dynamicClustering, dynamicOverlapMode,
    selectedPeaks, clusterPeakMode, clusterK, clusterMethod, subnucleosomalThreshold, accessibilityThreshold,
    syncPeaksToBackend, activeReadIds, selectedGenes, peakModes,
    selectedDatasets, selectedFootprints, selectedReadIds,
    analysisSampleCount, analysisSampleSeed,
    activeClusterBranch,
  } = useBrowserStore(useShallow(s => ({
    clusterAssignments: s.clusterAssignments, clusterPatterns: s.clusterPatterns,
    clusterCentroids: s.clusterCentroids, clusterPeakWidths: s.clusterPeakWidths, clusterMetricCohort: s.clusterMetricCohort,
    dynamicOverlapMode: s.dynamicOverlapMode,
    clusterPeakRegions: s.clusterPeakRegions, clusterFeatureRules: s.clusterFeatureRules, dynamicClustering: s.dynamicClustering,
    selectedPeaks: s.selectedPeaks, clusterPeakMode: s.clusterPeakMode, clusterK: s.clusterK, clusterMethod: s.clusterMethod,
    subnucleosomalThreshold: s.subnucleosomalThreshold, accessibilityThreshold: s.accessibilityThreshold,
    syncPeaksToBackend: s.syncPeaksToBackend, activeReadIds: s.activeReadIds,
    selectedGenes: s.selectedGenes, peakModes: s.peakModes,
    selectedDatasets: s.selectedDatasets,
    selectedFootprints: s.selectedFootprints, selectedReadIds: s.selectedReadIds,
    analysisSampleCount: s.analysisSampleCount, analysisSampleSeed: s.analysisSampleSeed,
    activeClusterBranch: s.activeClusterTreeNodeId ? s.clusterTreeNodes[s.activeClusterTreeNodeId] : null,
  })));

  // Group 3: Layout + UI config
  const { viewMode, autozoomDistance, panels } = useBrowserStore(useShallow(s => ({
    viewMode: s.viewMode, autozoomDistance: s.autozoomDistance, panels: s.panels,
  })));
  const activeQualityFilters = useBrowserStore(s => s.activeColormap.qualityFilters);
  const legacyLayerInference = useBrowserStore(s => s.legacyLayerInference);
  const legacyNucMinSize = useBrowserStore(s => s.legacyNucMinSize);
  const hideShortEndFootprints = useBrowserStore(s => s.hideShortEndFootprints);

  // DAF-C state
  const dafcLoaded = useDafcStore(s => s.dafcLoaded);

  const [trackList, setTrackList] = useState<TrackListEntry[]>([]);
  const [scanning, setScanning] = useState(false);
  // An automatic scan stopped by its time budget: the Scan control says so until a scan runs or the view moves.
  const [scanStopped, setScanStopped] = useState<string | null>(null);
  useEffect(() => { setScanStopped(null); }, [chrom, start, end]);
  const [clustering, setClustering] = useState(false);
  /** The panels a clustering run fits (their loading feedback); none known: the toolbar only. */
  const [clusteringScope, setClusteringScope] = useState<string[]>([]);
  useEffect(() => { if (!clustering) setClusteringScope([]); }, [clustering]);
  useEffect(() => { setClusteringBusy(clustering); return () => setClusteringBusy(false); }, [clustering]);
  // (Its request is listed too, under the same name: the toolbar shows one "Clustering…" per name.)
  useActivityFlag('clustering', clustering, { label: 'Clustering…', scope: clusteringScope, rank: 2 });

  // Export panel state
  const [showExportPanel, setShowExportPanel] = useState(false);
  const [showExportDataDialog, setShowExportDataDialog] = useState(false);
  const [showShortcuts, setShowShortcuts] = useState(false);

  // --- Extracted hooks ---
  const { handleCopyLink, linkCopied, initialPositionSet, suppressViewportSnapshotKey } = useUrlSync();
  useUrlPanel();
  useJupyterPolling();
  useCheckpointBridge();
  useTourTabAutostart();
  useDafcPolling();
  useDafcStatusBootstrap(!isRenderMode);
  useBrowserDataFetch(trackList, setTrackList, window.innerWidth);
  useAnnotationFetch();
  // Split panels whose reads are not known yet (a reopened session, redo): resolved from their rule.
  const panelsForSplit = useBrowserStore(s => s.panels);
  useEffect(() => { if (panelsForSplit.some(p => p.readSubset)) void resolveSplitPanels(); }, [panelsForSplit]);
  const { dragOver, handleDragEnter, handleDragLeave, handleDragOver, handleDrop } = useDragAndDrop();
  useAutoSave();
  useSettingsHistory();
  useSessionLog();

  useLiveFigureState();
  useRecentTracksSync();
  useEffect(() => (isRenderMode ? installRenderFigureBridge({
    loadStartupData: () => getTracks().then(res => setTrackList(res.tracks)),
  }) : undefined), [isRenderMode]);

  // Render-mode settlement: in headless render mode, mark ready after the
  // viewport stabilizes + the canvases have had two paint cycles. The Node
  // worker layers its own canvas-count-stable check on top, so this is the
  // optimistic "the React tree has applied the injected state" signal.
  useEffect(() => {
    if (typeof window === 'undefined' || !window.__FIBERBROWSER_RENDER_MODE) return;
    let cancelled = false;
    const finish = () => {
      if (cancelled) return;
      window.__fiberbrowserMarkRenderReady?.({
        chrom, start, end,
        panelCount: panels.length,
        canvasCount: document.querySelectorAll('canvas').length,
      });
    };
    // Two RAF cycles + a small idle delay so layout + initial paint complete
    // before we flip the flag. The worker still polls canvas-count stability.
    const raf1 = window.requestAnimationFrame(() => {
      const raf2 = window.requestAnimationFrame(() => {
        window.setTimeout(finish, 50);
      });
      void raf2;
    });
    return () => {
      cancelled = true;
      window.cancelAnimationFrame(raf1);
    };
  }, [chrom, start, end, panels]);

  const startupRetryToken = useStartupStore(s => s.retryToken);

  // Quality filters affect working-set construction and every downstream
  // analysis, so sync them even when the settings/editor panel is closed.
  const initialQualityFilterSync = useQualityFilterSync(activeQualityFilters, !isRenderMode, startupRetryToken);

  // Legacy layer inference affects broad/working-set cache construction and
  // therefore every analysis that consumes compact reads. Read-end footprints
  // under 90 bp are dropped when the server loads reads, so the read track and
  // every analysis see the same calls. Both confirm the server's applied values
  // (graph rows reload on them, not on the local edit).
  useLegacyLayerInferenceSync(legacyLayerInference, legacyNucMinSize, !isRenderMode);
  useReadEndFootprintsSync(hideShortEndFootprints, !isRenderMode);
  useReadSettingsWatch(!isRenderMode);

  // Fetch available tracks, datasets, and config on mount (and on startup retry)
  useEffect(() => {
    if (isRenderMode) return;
    let cancelled = false;
    useStartupStore.getState().beginHydration();
    // Idempotent default metaprofile seed — runs once per session-restore.
    // No-op when the seeded composite already exists in the cart.
    useBrowserStore.getState().seedDefaultMetaprofile();
    // Auto-hydrate the catalog (only) from the last autosave so loaded
    // tracks persist across reloads. The cart is intentionally NOT
    // restored here — users get a fresh cart (with just the seeded default
    // metaprofile) and must use the crash-recovery banner's Restore button
    // to get their previous cart configuration back. Viewport/datasets
    // also stay behind the explicit Restore flow.
    loadAutoSave().then(async (entry) => {
      if (!entry) return;
      const saved = entry.state;
      const store = useBrowserStore.getState();
      // Saved track presets always rehydrate — they're a small library and
      // the user expects them to persist independently of the active cart.
      if (saved.savedTracks && saved.savedTracks.length > 0 && store.savedTracks.length === 0) {
        store.setSavedTracks(saved.savedTracks);
      }
      if (store.catalog.length > 0) return; // catalog already hydrated
      if (!saved.catalog || saved.catalog.length === 0) return;
      store.setCatalog(saved.catalog);
      // Backend track indices are process-local, so catalog sources stay
      // metadata-only until a visible cart source or enabled rule needs them.
      useBrowserStore.getState().triggerRefresh();
    }).catch(() => {});
    getTracks().then(res => setTrackList(res.tracks)).catch(() => {});
    // A session opened (even an empty one), or a dataset added or closed, while these startup requests are out
    // replaces the store's datasets first; the startup list, fetched before it, must not overwrite them.
    const startupDatasets = startupDatasetsGuard();
    const startViewportGen = viewportMoveGeneration();
    // Keep tab-heartbeat dataset adoption deferred until initial datasets + initial_position settle so
    // datasets are never mounted prematurely onto the empty default locus. Bounded by per-attempt abort
    // deadlines AND an overall hydration timeout so an unresponsive server can never hang startup.
    const STARTUP_STATUS_TIMEOUT_MS = 10_000;
    const RETRY_STATUS_TIMEOUT_MS = 5_000;
    const STARTUP_HYDRATION_TIMEOUT_MS = 25_000;
    const startupController = new AbortController();
    beginStartupHydration();
    let hydrationDone = false;
    let statusTimer: ReturnType<typeof setTimeout> | undefined;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let hydrationTimer: ReturnType<typeof setTimeout> | undefined;
    const finishHydration = () => {
      if (statusTimer !== undefined) { clearTimeout(statusTimer); statusTimer = undefined; }
      if (retryTimer !== undefined) { clearTimeout(retryTimer); retryTimer = undefined; }
      if (hydrationTimer !== undefined) { clearTimeout(hydrationTimer); hydrationTimer = undefined; }
      if (hydrationDone) return;
      hydrationDone = true;
      endStartupHydration();
    };

    let statusGeneration: number | null = null;
    const applyStatusResponse = (res: Awaited<ReturnType<typeof getStatus>>, allowJump: boolean) => {
      if (cancelled) return;
      if (typeof res.workspace_generation === 'number') {
        statusGeneration = res.workspace_generation;
      }
      if (res.config?.prefetch_multiplier) {
        useBrowserStore.getState().setPrefetchMultiplier(res.config.prefetch_multiplier);
      }
      syncPrimerConfigFromStorage(res.primer_config).catch(() => {});
      if (res.has_fasta) {
        useBrowserStore.getState().setHasFasta(true);
        if (res.fasta_path) useBrowserStore.getState().setFastaPath(res.fasta_path);
      }
      // Hydrate the active genome so the frontend knows which reference the
      // backend already has loaded (e.g. carried over from a previous
      // session's template in public / session-isolation mode). Without this
      // the sidebar reads "no genome" and the GTF auto-load check in
      // App.tsx may skip re-fetching genes since it only gates on hasFasta.
      if (res.current_genome) {
        useBrowserStore.getState().setCurrentGenome(res.current_genome);
        // Bump refreshGeneration once the genome name is known so any
        // data-fetch effects (genes in viewport, gene track, etc.) re-run
        // against the right GTF.
        useBrowserStore.getState().triggerRefresh();
      }
      const currentView = useBrowserStore.getState();
      if (!initialPositionSet.current && (`${currentView.chrom}:${currentView.start}-${currentView.end}` !== openingViewport.current || !autoJumpAllowed(startViewportGen))) {
        initialPositionSet.current = true; // navigation, URL coords, or a session restore won the startup race
      }
      if (allowJump && res.initial_position && startupDatasets.stillApplies()
          && !initialPositionSet.current && autoJumpAllowed(startViewportGen)) {
        initialPositionSet.current = true;
        // Skip the server-driven initial position in render mode — the
        // headless worker has already called setState({chrom, start, end})
        // for the requested region, and racing setViewport here clobbers
        // it back to the server's default. (FiberCNN render-with-filter bug:
        // renders always landed on chr2L instead of the requested chr3R.)
        if (!window.__FIBERBROWSER_RENDER_MODE) {
          const targetKey = `${res.initial_position.chrom}:${res.initial_position.start}-${res.initial_position.end}`;
          const current = useBrowserStore.getState();
          suppressViewportSnapshotKey.current = `${current.chrom}:${current.start}-${current.end}` === targetKey ? null : targetKey;
          useBrowserStore.getState().setViewport(res.initial_position.chrom, res.initial_position.start, res.initial_position.end);
          if (DEBUG) console.log(`Initial position: ${res.initial_position.chrom}:${res.initial_position.start}-${res.initial_position.end} (${res.initial_position.gene_name})`);
        }
      }
      if (res.public_mode) {
        useBrowserStore.getState().setPublicMode(true);
      }
    };

    const initialDatasets = getDatasets({ signal: startupController.signal }).then(res => {
      if (!cancelled) {
        useStartupStore.getState().noteStartupDatasets(res.datasets.map(d => d.label || d.id));
      }
      return res;
    });

    let statusFailed = false;
    let statusError: unknown = null;
    const statusController = new AbortController();
    let statusTimedOut = false;
    const onStartupAbort = () => statusController.abort();
    startupController.signal.addEventListener('abort', onStartupAbort, { once: true });
    statusTimer = setTimeout(() => {
      statusTimedOut = true;
      statusFailed = true;
      statusError = new Error('Timed out waiting for the FiberBrowser server status.');
      statusController.abort();
    }, STARTUP_STATUS_TIMEOUT_MS);

    const needInitialPosition = !initialPositionSet.current && !linkChoseViewport() && !urlChoseViewport();
    const initialStatus = getStatus(needInitialPosition, { signal: statusController.signal }).then(res => {
      if (cancelled || statusTimedOut || statusController.signal.aborted) return;
      applyStatusResponse(res, true);
    }).catch(err => {
      statusFailed = true;
      if (!statusTimedOut) statusError = err;
    }).finally(() => {
      if (statusTimer !== undefined) { clearTimeout(statusTimer); statusTimer = undefined; }
      startupController.signal.removeEventListener('abort', onStartupAbort);
    });

    const overallTimeout = new Promise<never>((_, reject) => {
      hydrationTimer = setTimeout(() => {
        startupController.abort();
        reject(new Error('Timed out connecting to the FiberBrowser server.'));
      }, STARTUP_HYDRATION_TIMEOUT_MS);
    });

    // Settle reference, position and quality gates before the first reads;
    // the initial quality confirmation must not restart an already loading view.
    Promise.race([
      Promise.all([initialDatasets, initialStatus, initialQualityFilterSync]),
      overallTimeout,
    ]).then(async ([res]) => {
      if (cancelled) return;
      if (hydrationTimer !== undefined) { clearTimeout(hydrationTimer); hydrationTimer = undefined; }
      if (statusError && res.datasets.length === 0) {
        if (!statusTimedOut && statusError instanceof DOMException && statusError.name === 'AbortError') {
          useStartupStore.getState().finishHydration();
          return;
        }
        useStartupStore.getState().setStartupError(formatRequestError(statusError, 'Could not connect to the FiberBrowser server.'));
        return;
      }
      // A replacement that won the startup race (utils/startupDatasets: dataset generation) keeps its datasets; a
      // metadata refresh that only re-mapped the still-empty list (e.g. the hub refreshing layers) does not count.
      if (!startupDatasets.stillApplies()) {
        useStartupStore.getState().finishHydration();
        return;
      }
      if (statusFailed && res.datasets.length > 0 && startupDatasets.stillApplies()) {
        const retryController = new AbortController();
        let retryTimedOut = false;
        const onRetryAbort = () => retryController.abort();
        startupController.signal.addEventListener('abort', onRetryAbort, { once: true });
        retryTimer = setTimeout(() => {
          retryTimedOut = true;
          retryController.abort();
        }, RETRY_STATUS_TIMEOUT_MS);
        try {
          const wantPos = !initialPositionSet.current && !linkChoseViewport() && !urlChoseViewport()
            && autoJumpAllowed(startViewportGen) && !window.__FIBERBROWSER_RENDER_MODE;
          const retryRes = await getStatus(wantPos, { signal: retryController.signal }).catch(() => null);
          if (cancelled) return;
          if (!retryTimedOut && !retryController.signal.aborted && retryRes && startupDatasets.stillApplies()) {
            applyStatusResponse(retryRes, wantPos);
          }
        } finally {
          if (retryTimer !== undefined) { clearTimeout(retryTimer); retryTimer = undefined; }
          startupController.signal.removeEventListener('abort', onRetryAbort);
        }
      }
      if (cancelled) return;
      useStartupStore.getState().finishHydration();
      if (!startupDatasets.stillApplies()) return;
      useBrowserStore.getState().setDatasets(res.datasets);
      useBrowserStore.getState().initModTypeDefaults();
      // Bind startup datasets and status to one applied generation ONLY AFTER datasets are applied.
      // If status and datasets came from different server generations, adopt the older applied
      // generation and observe the newer one so hydration reconciles instead of suppressing it.
      const datasetsGeneration = typeof res.workspace_generation === 'number' ? res.workspace_generation : null;
      if (datasetsGeneration !== null && statusGeneration !== null) {
        adoptInitialWorkspaceGeneration(Math.min(datasetsGeneration, statusGeneration));
        if (datasetsGeneration !== statusGeneration) {
          observeWorkspaceGeneration(Math.max(datasetsGeneration, statusGeneration));
        }
      } else if (datasetsGeneration !== null) {
        adoptInitialWorkspaceGeneration(datasetsGeneration);
      } else if (statusGeneration !== null) {
        adoptInitialWorkspaceGeneration(statusGeneration);
      }
    }).catch(err => {
      startupController.abort();
      if (cancelled) return;
      if (err instanceof DOMException && err.name === 'AbortError') {
        useStartupStore.getState().finishHydration();
        return;
      }
      useStartupStore.getState().setStartupError(formatRequestError(err, 'Could not connect to the FiberBrowser server.'));
    }).finally(finishHydration);

    return () => { cancelled = true; startupController.abort(); finishHydration(); };
  }, [isRenderMode, initialPositionSet, suppressViewportSnapshotKey, initialQualityFilterSync, startupRetryToken]);

  // Re-fetch tracks/chroms/status when refreshGeneration is bumped (replaces window.refreshBrowserTracks)
  // IMPORTANT: This effect must NOT navigate the viewport. Dataset/track additions trigger
  // refreshGeneration, and navigating here would reset the user's position + clustering.
  // Genome-change navigation is handled explicitly by the genome loading handlers.
  const refreshGeneration = useBrowserStore(s => s.refreshGeneration);
  // Where the main view was when the page opened: once the user has gone
  // somewhere else, a later initial position (e.g. once a dataset on another
  // assembly got its own reference and no longer blocks it) must not move it.
  const openingViewport = useRef<string | null>(null);
  if (openingViewport.current === null) {
    const s0 = useBrowserStore.getState();
    openingViewport.current = `${s0.chrom}:${s0.start}-${s0.end}`;
  }
  useEffect(() => {
    if (isRenderMode) return;
    if (refreshGeneration === 0) return; // skip initial mount
    const refreshViewportGen = viewportMoveGeneration();
    const refreshDatasets = startupDatasetsGuard();
    getTracks().then(res => setTrackList(res.tracks)).catch(() => {});
    getChromosomes().then(res => {
      useBrowserStore.getState().setChroms(res.chroms);
    }).catch(() => {});
    getStatus(!initialPositionSet.current && !linkChoseViewport() && !urlChoseViewport()).then(res => {
      syncPrimerConfigFromStorage(res.primer_config).catch(() => {});
      if (res.has_fasta) {
        useBrowserStore.getState().setHasFasta(true);
        if (res.fasta_path) useBrowserStore.getState().setFastaPath(res.fasta_path);
      }
      // Rehydrate current_genome without calling triggerRefresh here — this
      // handler ALREADY runs because refreshGeneration bumped, and calling
      // triggerRefresh would self-trigger an infinite loop of /api/reads
      // fetches. The mount handler above bumps once; that's sufficient.
      if (res.current_genome) {
        useBrowserStore.getState().setCurrentGenome(res.current_genome);
      }
      // Only set initial position on first load (before user has navigated).
      // Skip in render mode — see comment above.
      const st = useBrowserStore.getState();
      if (!initialPositionSet.current && (`${st.chrom}:${st.start}-${st.end}` !== openingViewport.current || !autoJumpAllowed(refreshViewportGen))) {
        initialPositionSet.current = true;  // the user has moved the view since it opened
      }
      if (res.initial_position && !initialPositionSet.current && !window.__FIBERBROWSER_RENDER_MODE
          && autoJumpAllowed(refreshViewportGen) && refreshDatasets.stillApplies()) {
        initialPositionSet.current = true;
        const targetKey = `${res.initial_position.chrom}:${res.initial_position.start}-${res.initial_position.end}`;
        const current = useBrowserStore.getState();
        suppressViewportSnapshotKey.current = `${current.chrom}:${current.start}-${current.end}` === targetKey ? null : targetKey;
        useBrowserStore.getState().setViewport(res.initial_position.chrom, res.initial_position.start, res.initial_position.end);
        if (DEBUG) console.log(`Updated position after dataset load: ${res.initial_position.chrom}:${res.initial_position.start}-${res.initial_position.end}`);
      }
    }).catch(() => {});
  }, [refreshGeneration, isRenderMode, initialPositionSet, suppressViewportSnapshotKey]);

  // Hidden clusters fill the display from the whole working set (features/clusterRefill).
  useClusterRefill();
  // Follow-mode cluster pop-outs grow via refill on pan/zoom-out within the fitted region.
  usePopoutFollow();
  // Loading feedback (components/ActivityFeedback.tsx): the stores' running states + server activities.
  useActivityMirrors();
  useServerActivity();

  // Dynamic re-clustering when the viewport (or display cohort settings) changes. Combinatorial
  // uses binary patterns; other methods (kmeans, etc.) use per-cluster centroids.
  const lastDynamicClusterRef = useRef<{ chrom: string; start: number; end: number; cohortKey: string } | null>(null);
  // Fit-time per-dataset cohort keys and fitted window state keys for the current root fit
  // (never overwritten by pans to other viewports, so returning to the saved viewport after
  // changing display mode or selecting an unclustered copy panel still reassigns).
  const fitViewportCohortKeysRef = useRef<Record<string, string> | null>(null);
  const fitViewportWindowKeysRef = useRef<Set<string> | null>(null);
  const fitViewportWindowDigestsRef = useRef<Record<string, string> | null>(null);
  const clusterBusy = useAnalysisProgress(p => p.activeKind === 'cluster' || p.clusteringBusy);
  const dynamicPinnedReadIds = useReadActionsStore(s => s.pinnedReadIds);
  const dynamicExcludedReadIds = useReadActionsStore(s => s.excludedReadIds);
  const dynamicFitKeysDigest = useBrowserStore(s => {
    const ids = getTargetDatasetIds(s.selectedDatasets, s.panels, s.datasets);
    return JSON.stringify(ids.map(id => [id, dynamicFitCohortKey(s, id, dynamicPinnedReadIds)]));
  });
  const eligibleDynamicWindowsFor = useCallback((
    s: ReturnType<typeof useBrowserStore.getState>,
    excluded: ReturnType<typeof useReadActionsStore.getState>['excludedReadIds'],
  ) => {
    const targetIds = getTargetDatasetIds(s.selectedDatasets, s.panels, s.datasets);
    const targetKeyMap = getStateKeyMap(s.selectedDatasets, s.panels, s.datasets);
    const modelSpace = s.clusterModelLabelSpace ?? dominantLabelSpace(s, Object.values(targetKeyMap).flat());
    const keyMap = modelReassignmentKeys(targetKeyMap, s, modelSpace);
    const eligibleDsIds = targetIds.filter(id => keyMap[id]?.length);
    const allowedKeys = new Set(Object.values(keyMap).flat());
    return dynamicReassignWindows(s, excluded, eligibleDsIds, allowedKeys)
      .filter(w => refillRequestKey(s, w.result_key, excluded) == null);
  }, []);
  const dynamicWindowDigestFor = useCallback((
    s: ReturnType<typeof useBrowserStore.getState>,
    excluded: ReturnType<typeof useReadActionsStore.getState>['excludedReadIds'],
  ) => (
    eligibleDynamicWindowsFor(s, excluded)
      .map(w => `${w.result_key}@${w.chrom}:${w.start}-${w.end}#${scopeDigestOf({ read_ids: w.read_ids, exclude_read_ids: w.exclude_read_ids, filter_groups: w.filter_groups })}`)
      .sort()
      .join(',')
  ), [eligibleDynamicWindowsFor]);
  // Track each eligible dynamic window's state key, viewport, and read-scope digest so switching
  // between copies of a dataset or clearing an exclusion/filter invalidates completion.
  const dynamicTargetWindowKeys = useBrowserStore(s => dynamicWindowDigestFor(s, dynamicExcludedReadIds));
  const dynamicRefillOwnedKey = useBrowserStore(s =>
    s.panels
      .filter(p => p.contentType === 'dataset' && Boolean(p.stateKey ?? p.datasetId))
      .map(p => (p.stateKey ?? p.datasetId)!)
      .filter(k => refillRequestKey(s, k, dynamicExcludedReadIds) != null)
      .sort()
      .join(','),
  );
  // Reflect settled display sampling levels for this viewport so reassignment upgrades to
  // full_working_set_datasets whenever the display track loaded unsampled (e.g. uncapped
  // backgroundReadCap or warm unsampled cache on another layer).
  const dynamicDisplaySamplingKey = useBrowserStore(s =>
    s.panels
      .filter(p => p.contentType === 'dataset' && Boolean(p.stateKey ?? p.datasetId))
      .map(p => {
        const k = (p.stateKey ?? p.datasetId)!;
        const st = s.readTrackStatus?.[k];
        if (!st || st.loading || st.stale || st.fetchFailed || st.zoomedOut || st.chrom !== chrom || st.start !== start || st.end !== end) {
          return `${k}:pending`;
        }
        return `${k}:${st.samplingLevel === 0 ? 'full' : (st.samplingLevel ?? 'unknown')}`;
      })
      .sort()
      .join(','),
  );
  const dynamicModelKey = useBrowserStore(s => {
    const modelObj = Object.keys(s.clusterPatterns ?? {}).length > 0 ? s.clusterPatterns : s.clusterCentroids;
    return `${s.clusterModelLabelSpace ?? ''}|${s.clusterModelSignature ?? ''}|${fitIdentity(modelObj)}`;
  });
  const dynamicCohortKey = useMemo(
    () => JSON.stringify([dynamicFitKeysDigest, dynamicTargetWindowKeys, dynamicRefillOwnedKey, dynamicDisplaySamplingKey, analysisSampleSeed || '', dynamicModelKey]),
    [dynamicFitKeysDigest, dynamicTargetWindowKeys, dynamicRefillOwnedKey, dynamicDisplaySamplingKey, analysisSampleSeed, dynamicModelKey],
  );
  const activeClusterBranchDynamicKey = useMemo(
    () => clusterBranchDynamicScopeKey(activeClusterBranch),
    [activeClusterBranch],
  );

  useEffect(() => {
    const hasPatterns = Object.keys(clusterPatterns).length > 0;
    const hasCentroids = Object.keys(clusterCentroids).length > 0;
    if (DEBUG) console.log(`[DynamicCluster Effect] Triggered: dynamicClustering=${dynamicClustering}, patterns=${Object.keys(clusterPatterns).length}, centroids=${Object.keys(clusterCentroids).length}, peakRegions=${clusterPeakRegions.length}`);

    if (!dynamicClustering || (!hasPatterns && !hasCentroids) || clusterPeakRegions.length === 0) {
      if (DEBUG) console.log(`[DynamicCluster Effect] Skipped: missing prerequisites`);
      return;
    }

    if (clustering || clusterBusy) {
      if (DEBUG) console.log(`[DynamicCluster Effect] Skipped: clustering run in progress`);
      return;
    }

    const captureCurrentFitKeys = () => {
      const sNow = useBrowserStore.getState();
      const pinsNow = useReadActionsStore.getState().pinnedReadIds;
      const idsNow = getTargetDatasetIds(sNow.selectedDatasets, sNow.panels, sNow.datasets);
      return Object.fromEntries(idsNow.map(id => [id, dynamicFitCohortKey(sNow, id, pinsNow)]));
    };
    const captureCurrentWindowDigests = () => {
      const sNow = useBrowserStore.getState();
      const exclNow = useReadActionsStore.getState().excludedReadIds;
      return Object.fromEntries(
        eligibleDynamicWindowsFor(sNow, exclNow).map(w => [
          w.result_key,
          `${w.chrom}:${w.start}-${w.end}#${scopeDigestOf({ read_ids: w.read_ids, exact_read_ids: w.exact_read_ids, exclude_read_ids: w.exclude_read_ids, filter_groups: w.filter_groups })}`,
        ]),
      );
    };
    const captureCurrentWindowKeys = () => new Set(Object.keys(captureCurrentWindowDigests()));

    // Right after a restore or browser-action fit, the saved clusters are for this exact view.
    const restoredView = useBrowserStore.getState().restoredClusterViewport;
    if (restoredView) {
      useBrowserStore.setState({ restoredClusterViewport: null } as any);
      if (restoredView.chrom === chrom && restoredView.start === start && restoredView.end === end) {
        fitViewportCohortKeysRef.current = captureCurrentFitKeys();
        const digests = captureCurrentWindowDigests();
        fitViewportWindowDigestsRef.current = digests;
        fitViewportWindowKeysRef.current = new Set(Object.keys(digests));
        lastDynamicClusterRef.current = { chrom, start, end, cohortKey: dynamicCohortKey };
        return;
      }
    }

    const atSavedBranchViewport = isClusterBranchAtViewport(activeClusterBranch, chrom, start, end);
    const sAtCheck = useBrowserStore.getState();
    const currentKeysByDs = captureCurrentFitKeys();
    const currentWindowDigests = captureCurrentWindowDigests();
    const currentWindowKeySet = new Set(Object.keys(currentWindowDigests));
    const changedRootDatasets = new Set<string>();
    const newlyEligibleRootWindows = new Set<string>();
    if (atSavedBranchViewport && !activeClusterBranch?.parentId) {
      const targetIdsAtCheck = getTargetDatasetIds(sAtCheck.selectedDatasets, sAtCheck.panels, sAtCheck.datasets);
      const targetKeyMapAtCheck = getStateKeyMap(sAtCheck.selectedDatasets, sAtCheck.panels, sAtCheck.datasets);
      for (const dsId of targetIdsAtCheck) {
        const curKey = currentKeysByDs[dsId];
        const sks = targetKeyMapAtCheck[dsId] ?? [dsId];
        let matchedPrepKey = false;
        for (const sk of sks) {
          const prep = sAtCheck.clusterPreparationSamples?.[sk];
          if (prep && prep.method === 'displayed_only_v1' && prep.chrom === chrom && prep.start === start && prep.end === end && prep.fit_cohort_key) {
            matchedPrepKey = true;
            if (prep.fit_cohort_key !== curKey || (prep.sample_seed && prep.sample_seed !== (analysisSampleSeed || ''))) {
              changedRootDatasets.add(dsId);
            }
          }
        }
        if (!matchedPrepKey) {
          const baseline = fitViewportCohortKeysRef.current?.[dsId];
          if (baseline != null && baseline !== curKey) changedRootDatasets.add(dsId);
        }
      }
      if (fitViewportCohortKeysRef.current == null) {
        fitViewportCohortKeysRef.current = currentKeysByDs;
      }
      if (fitViewportWindowKeysRef.current == null) {
        fitViewportWindowKeysRef.current = currentWindowKeySet;
        fitViewportWindowDigestsRef.current = currentWindowDigests;
      } else {
        for (const wk of currentWindowKeySet) {
          if (
            !fitViewportWindowKeysRef.current.has(wk)
            || (fitViewportWindowDigestsRef.current != null && fitViewportWindowDigestsRef.current[wk] !== currentWindowDigests[wk])
          ) {
            newlyEligibleRootWindows.add(wk);
          }
        }
      }
    }
    const rootCohortChanged = changedRootDatasets.size > 0 || newlyEligibleRootWindows.size > 0;
    if (atSavedBranchViewport && !rootCohortChanged) {
      if (DEBUG) console.log('[DynamicCluster Effect] Skipped: preserving active cluster branch snapshot at its saved viewport');
      // Strip any transient dynamic-pan projections when returning to the unchanged saved fit viewport (Round 18 H1).
      const stRet = useBrowserStore.getState();
      const dynMap = stRet.clusterDynamicAdded ?? {};
      for (const [sk, dynEntries] of Object.entries(dynMap)) {
        if (!dynEntries || Object.keys(dynEntries).length === 0) continue;
        const live = stRet.clusterAssignments[sk];
        if (!live) continue;
        if (refillRequestKey(stRet, sk, useReadActionsStore.getState().excludedReadIds) != null) continue;
        const clean = fittedOnlyAssignments(live, dynEntries);
        stRet.setClusterAssignments(sk, clean, {
          mirror: false,
          preservePreparation: true,
          ...(stRet.clusterLabelSpace?.[sk] ? { labelSpace: stRet.clusterLabelSpace[sk] } : {}),
        });
      }
      lastDynamicClusterRef.current = { chrom, start, end, cohortKey: dynamicCohortKey };
      return;
    }

    const peaksInView = clusterPeakRegions.some(
      p => p.start < end && p.end > start
    );

    if (DEBUG) {
      console.log(`[DynamicCluster Effect] Viewport: ${start}-${end}, peaksInView=${peaksInView}`);
      clusterPeakRegions.forEach((p, i) => {
        const visible = p.start < end && p.end > start;
        console.log(`[DynamicCluster Effect]   Peak ${i}: ${p.start}-${p.end}, visible=${visible}`);
      });
    }

    if (!peaksInView) {
      if (DEBUG) console.log('[DynamicCluster Effect] All cluster peaks out of view, disabling');
      useBrowserStore.getState().setDynamicClustering(false);
      return;
    }

    const lastCluster = lastDynamicClusterRef.current;
    if (
      lastCluster
      && lastCluster.chrom === chrom
      && lastCluster.start === start
      && lastCluster.end === end
      && lastCluster.cohortKey === dynamicCohortKey
    ) {
      if (DEBUG) console.log(`[DynamicCluster Effect] Skipped: same viewport and cohort`);
      return;
    }

    if (DEBUG) console.log(`[DynamicCluster Effect] Will re-cluster in 300ms`);

    const controller = new AbortController();
    const timeoutId = setTimeout(async () => {
      if (controller.signal.aborted || isClusteringBusy()) return;
      const runIdAtStart = clusterRunRef.current;

      const targetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
      const targetKeyMap = getStateKeyMap(selectedDatasets, panels, datasets);
      // The model's fit: only panels it numbered (or not yet clustered) are reassigned with it; a panel another fit
      // numbered keeps its labels (its numbers name other patterns). (A model restored without one recorded: the
      // space most of its panels are in.)
      const atStart = useBrowserStore.getState();
      const fitSignatureAtStart = atStart.clusterModelSignature;
      const modelSpace = atStart.clusterModelLabelSpace ?? dominantLabelSpace(atStart, Object.values(targetKeyMap).flat());
      // (Panels the cluster refill owns are left to it: 3.1.4 merge Codex #3.)
      const keyMap = withoutRefilledPanels(modelReassignmentKeys(targetKeyMap, atStart, modelSpace), atStart,
        useReadActionsStore.getState().excludedReadIds as HiddenReads);
      const datasetIds = targetIds.filter(id => keyMap[id]?.length);
      if (datasetIds.length === 0) return;
      // One window per panel the model numbered, with the reads it shows (Codex round 3 #5): its read filter, split,
      // notebook filter and branch, less the reads hidden in it; a copy another fit numbered gets nothing.
      // Exclude panels currently eligible for focused-cluster refill: refill owns those panels with its distance cutoff.
      const allowedKeys = new Set(Object.values(keyMap).flat());
      const excludedAtStart = useReadActionsStore.getState().excludedReadIds;
      const dynamicWindows = dynamicReassignWindows(atStart, excludedAtStart, datasetIds, allowedKeys)
        .filter(w => refillRequestKey(atStart, w.result_key, excludedAtStart) == null)
        // At the saved root fit viewport, only reassign datasets whose display cohort changed
        // OR newly eligible model-compatible copy windows, preserving already-fitted windows.
        .filter(w => !rootCohortChanged || changedRootDatasets.has(w.dataset_id) || newlyEligibleRootWindows.has(w.result_key));
      // No eligible window (a linked peer, folded panel, or focused-refill panel): nothing to reassign; an empty window
      // list would be a dataset-wide request without the panels' scopes (Codex round 4 #6).
      if (dynamicWindows.length === 0) return;
      const activeDatasetIds = Array.from(new Set(dynamicWindows.map(w => w.dataset_id)));

      if (DEBUG) {
        console.log(`[DynamicCluster] Assigning reads to ${Object.keys(clusterPatterns).length} clusters`);
        console.log(`[DynamicCluster] Peak regions (absolute): ${clusterPeakRegions.map(p => `${p.start}-${p.end}`).join(', ')}`);
        console.log(`[DynamicCluster] Patterns: ${JSON.stringify(clusterPatterns)}`);
      }

      try {
        const peakRegionsWithMode = clusterPeakRegions.map(p => ({
          start: p.start,
          end: p.end,
          mode: (p.mode || 'accessibility') as import('../types').PeakMode
        }));

        const useCentroids = Object.keys(clusterPatterns).length === 0 && Object.keys(clusterCentroids).length > 0;
        const dynamicFullWorkingSet = displayDisablesSampling(atStart);
        const dynamicFullDatasets = activeDatasetIds.filter(id => {
          if (atStart.loadAllReads?.[id]) return true;
          // If the display track settled unsampled (samplingLevel === 0) for this viewport
          // (e.g. uncapped backgroundReadCap or a warm unsampled cache), match it in reassignment.
          return dynamicWindows.some(w => {
            if (w.dataset_id !== id) return false;
            const st = atStart.readTrackStatus?.[w.result_key];
            return Boolean(
              st && !st.loading && !st.stale && !st.fetchFailed && !st.zoomedOut
              && st.chrom === w.chrom && st.start === w.start && st.end === w.end
              && st.samplingLevel === 0,
            );
          });
        });
        const activePins = useReadActionsStore.getState().pinnedReadIds;
        // Compute with publish:false so an in-flight pan reassignment that gets superseded by
        // focused-cluster refill ("Hide others") never mutates server cluster_assignments;
        // accepted per-panel results are published below after the current-panel refill check.
        const res = await trackActivity('Reassigning reads to clusters…', () => assignToClusters(
          chrom, start, end,
          peakRegionsWithMode,
          clusterPatterns,
          activeDatasetIds,
          spanningOnly,
          subnucleosomalThreshold,
          accessibilityThreshold,
          {
            sampleSeed: analysisSampleSeed,
            clusterFeatureRules,
            // (The windows carry each panel's branch scope; a dataset-level branch list on top would empty a panel
            // outside the branch: Codex round 4 #5.)
            viewports: dynamicWindows,
            labelSpace: modelSpace,
            signal: controller.signal,
            overlapMode: dynamicOverlapMode,
            publish: false,
            fullWorkingSet: dynamicFullWorkingSet,
            ...(dynamicFullDatasets.length > 0 ? { fullWorkingSetDatasets: dynamicFullDatasets } : {}),
            ...(activePins.length > 0 ? { pinIds: activePins } : {}),
            ...(useCentroids ? {
              centroids: clusterCentroids,
              peakWidths: clusterPeakWidths,
            } : {}),
            // The fit's molecule metric cohort: a scalar-defined cluster keeps its reads when the view changes.
            metricCohort: clusterMetricCohort,
          }
        ), { scope: dynamicWindows.map(w => w.result_key) });

        // Never merge stale reassignment into a newer clustering run or in-flight fit (Round 33 H2).
        if (
          res?.stale
          || controller.signal.aborted
          || isClusteringBusy()
          || clusterRunRef.current !== runIdAtStart
          || useBrowserStore.getState().clusterModelSignature !== fitSignatureAtStart
        ) {
          return;
        }

        const nowAfter = useBrowserStore.getState();
        const excludedAfter = useReadActionsStore.getState().excludedReadIds;
        const windowDatasetByKey = new Map(dynamicWindows.map(w => [w.result_key, w.dataset_id]));
        const acceptedForServer: Record<string, Record<string, number>> = {};
        const acceptedTokens: Record<string, string> = {};
        const pendingApplies: Array<{
          actualDatasetId: string;
          sk: string;
          result: (typeof res.results)[string];
          assignments: Record<string, number>;
        }> = [];
        for (const [resultKey, result] of Object.entries(res.results)) {
          const actualDatasetId = (result as { dataset_id?: string }).dataset_id
            ?? windowDatasetByKey.get(resultKey)
            ?? panels.find(p => (p.stateKey ?? p.datasetId) === resultKey)?.datasetId
            ?? resultKey;
          if (DEBUG) console.log(`[DynamicCluster] Result for ${resultKey} (${actualDatasetId}):`, {
            assignmentCount: Object.keys(result.assignments || {}).length,
            clusterCounts: result.cluster_counts,
          });
          for (const sk of dynamicResultKeys(resultKey, keyMap, allowedKeys)) {
            // If focused-cluster refill became active for this panel meanwhile, let refill own it
            // so ordinary reassignment (no max_distance) never overwrites refill's distance cutoff.
            if (refillOwnsPanel(nowAfter, sk, excludedAfter) || refillRequestKey(nowAfter, sk, excludedAfter) != null) continue;
            const assignments = result.assignments || {};
            pendingApplies.push({ actualDatasetId, sk, result, assignments });
            if (sk === actualDatasetId && Object.keys(assignments).length > 0 && result.publish_token) {
              acceptedForServer[actualDatasetId] = assignments;
              acceptedTokens[actualDatasetId] = result.publish_token;
            }
          }
        }
        let pubRes: { ok: boolean; publishedDatasets: string[]; localOnlyDatasets: string[]; rejectedDatasets: string[]; aborted?: boolean } = {
          ok: true,
          publishedDatasets: [],
          localOnlyDatasets: [],
          rejectedDatasets: [],
        };
        if (Object.keys(acceptedForServer).length > 0) {
          pubRes = await publishAcceptedDynamicAssignments(
            chrom,
            start,
            end,
            acceptedForServer,
            modelSpace,
            acceptedTokens,
            { signal: controller.signal },
          );
          if (
            controller.signal.aborted
            || isClusteringBusy()
            || clusterRunRef.current !== runIdAtStart
            || useBrowserStore.getState().clusterModelSignature !== fitSignatureAtStart
          ) {
            return;
          }
        }
        const rejectedDatasetSet = new Set(pubRes.rejectedDatasets);
        const acceptedDatasetSet = new Set([...pubRes.publishedDatasets, ...pubRes.localOnlyDatasets]);
        const nowFinal = useBrowserStore.getState();
        const excludedFinal = useReadActionsStore.getState().excludedReadIds;
        for (const { actualDatasetId, sk, result, assignments } of pendingApplies) {
          if (rejectedDatasetSet.has(actualDatasetId)) continue;
          if (acceptedForServer[actualDatasetId] && !acceptedDatasetSet.has(actualDatasetId)) continue;
          if (refillRequestKey(nowFinal, sk, excludedFinal) != null) continue;
          // Dynamic (navigation-driven) reassignment is a partial viewport
          // projection. Merge it into live state for a stable cohort, but
          // never mirror it into the saved tree node or erase fit provenance.
          useBrowserStore.getState().setClusterAssignments(
            sk,
            assignments,
            { mirror: false, merge: true, transientDynamic: true, ...(modelSpace ? { labelSpace: modelSpace } : {}) },
          );
          if (result.record_sources) adoptLinearSources(sk, datasets.find(d => d.id === actualDatasetId)?.id
            ?? panels.find(p => (p.stateKey ?? p.datasetId) === sk)?.datasetId ?? actualDatasetId, result.record_sources, true);
          if (result.cluster_counts) {
            const counts = result.cluster_counts as Record<number, number>;
            const order = mergeClusterOrder(
              useBrowserStore.getState().clusterOrder[sk],
              Object.entries(counts).map(([id, n]) => [parseInt(id), n] as [number, number]),
            );
            if (order) useBrowserStore.getState().setClusterOrder(sk, order, { mirror: false });
          }
        }
        if (pubRes.ok) {
          lastDynamicClusterRef.current = { chrom, start, end, cohortKey: dynamicCohortKey };
        } else {
          lastDynamicClusterRef.current = null;
        }

        if (DEBUG) console.log('[DynamicCluster] Complete:', Object.fromEntries(
          Object.entries(res.results).map(([k, v]) => [k, {
            reads: Object.keys(v.assignments || {}).length,
            clusters: v.cluster_counts
          }])
        ));
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return;
        console.error('Dynamic clustering failed:', err);
      }
    }, 300);

    return () => { clearTimeout(timeoutId); controller.abort(); };
  }, [chrom, start, end, dynamicCohortKey, dynamicClustering, clustering, clusterBusy, clusterPatterns, clusterCentroids, clusterPeakWidths, clusterMetricCohort, dynamicOverlapMode, clusterPeakRegions, clusterFeatureRules, activeClusterBranchDynamicKey, datasets, selectedDatasets, panels, spanningOnly, subnucleosomalThreshold, accessibilityThreshold, analysisSampleSeed]);

  // Helper: collect read IDs for scanning
  const collectScanReadIds = useCallback(() => {
    const targetDsIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
    const targetDatasets = targetDsIds.map(id => datasets.find(d => d.id === id)).filter((d): d is typeof datasets[0] => !!d);
    const scanKeyMap = getStateKeyMap(selectedDatasets, panels, datasets);
    const readIdsByDataset: Record<string, string[]> = {};
    let totalReads = 0;
    const emptyDisplayedDatasets = new Set<string>();
    for (const ds of targetDatasets) {
      const stateKeys = scanKeyMap[ds.id] || [ds.id];
      // Union over the dataset's panels (a CT | GA split scans both strands;
      // one strand panel scans that strand).
      const ids = new Set<string>();
      for (const sk of stateKeys) for (const id of activeReadIds[sk] ?? []) ids.add(id);
      if (ids.size > 0) {
        readIdsByDataset[ds.id] = [...ids];
        totalReads += ids.size;
        continue;
      }
      // An empty/loading display never expands into an unscoped full scan.
      emptyDisplayedDatasets.add(ds.id);
    }
    const scanTargets = targetDatasets.filter(ds => !emptyDisplayedDatasets.has(ds.id));
    const loadedDatasetIds = Object.keys(readIdsByDataset);
    return { targetDsIds, targetDatasets: scanTargets, readIdsByDataset, loadedDatasetIds, totalReads };
  }, [datasets, selectedDatasets, panels, activeReadIds]);

  // Per-rule scan handler — scans peaks for a single rule
  const scanPeaksForRule = useCallback(async (ruleId: string, signal?: AbortSignal) => {
    const state = useBrowserStore.getState();
    if (signal?.aborted) return;
    if (state.peaksLocked) {
      if (DEBUG) console.log(`[Scan rule] Skipped "${ruleId}" because peaks are locked`);
      return;
    }
    const rule = state.peakRules.find(r => r.id === ruleId);
    if (!rule || !isScannedRule(rule)) return;

    const { targetDatasets, readIdsByDataset, loadedDatasetIds } = collectScanReadIds();
    if (targetDatasets.length === 0) return;
    const scanSingle = targetDatasets.length === 1;
    const singleDatasetId = scanSingle ? targetDatasets[0].id : undefined;
    const scanDatasetIds = loadedDatasetIds.length > 0
      ? loadedDatasetIds
      : targetDatasets.map(d => d.id);

    if (DEBUG) console.log(`=== Scan rule "${rule.name}" (${rule.source}) ===`);

    // Results are for this view: once the view moved or the scan was cancelled,
    // they'd be the previous region's peaks.
    const scanScope = peakScanScope(state, ruleId);
    const stillCurrent = () => {
      const now = useBrowserStore.getState();
      return !signal?.aborted && now.chrom === chrom && now.start === start && now.end === end
        && peakScanScope(now, ruleId) === scanScope;
    };
    // Signal sources read one dataset: the targeted (selected) one, through
    // its panel's profile key.
    const scanDataset = targetDatasets[0];
    const profileKeyFor = (datasetId: string | undefined) => {
      if (!datasetId) return undefined;
      const st = useBrowserStore.getState();
      const panel = st.panels.find(p => p.contentType === 'dataset' && p.datasetId === datasetId && isMainViewPanel(p)
        && (st.selectedDatasets.size === 0 || st.selectedDatasets.has(p.id)));
      return panel?.stateKey ?? datasetId;
    };
    const profileFor = (datasetId: string | undefined) => {
      const profiles = useBrowserStore.getState().datasetProfiles;
      const key = profileKeyFor(datasetId);
      return (key ? profiles[key] : undefined) ?? (datasetId ? profiles[datasetId] : undefined);
    };

    try {
      // Built-in sources, modification marks and any interval layer route through scanPeaks
      const scanSource = serverScanSource(rule.source);
      if (scanSource) {
        const thresholds = {
          smoothWidth: rule.smoothWidth,
          thresholdStrong: rule.thresholds[0],
          thresholdMedium: rule.thresholds[1],
          thresholdWeak: rule.thresholds[2],
          thresholdRare: rule.thresholds[3],
        };
        // A host drawing its graph on this view's contig: the scan runs on graph node columns, every haplotype
        // pooled per column (graph features; features/graphPanel/graphScan.ts).
        const graphRes = await extendedPeakScan(useBrowserStore.getState(), {
          chrom, start, end, source: scanSource, minWidth: rule.minPeakWidth, minReads: rule.minReads, thresholds,
          sampleSeed: analysisSampleSeed, signal,
        });
        if (graphRes) {
          if (!stillCurrent()) return;
          const graphPeaks: import('../types').FirePeak[] = graphRes.peaks.map(p => ({
            start: p.start, end: p.end, index: p.index, layer: p.layer, score: p.score, threshold: p.threshold, width: p.width,
            ...(p.graph ? { graph: p.graph } : {}),
            ...(p.graph && p.graph.kind !== 'target' ? { sourceLabel: `Graph: ${p.graph.label ? `insertion ${p.graph.label}` : 'insertion'}` } : {}),
          }));
          if (rule.source === 'accessibility' || rule.source === 'fire') {
            useBrowserStore.setState({ fireSignal: graphRes.signal ?? [], fireTrackType: 'none' });
          }
          useBrowserStore.getState().setPeaksByRule(rule.id, graphPeaks);
          useBrowserStore.getState().setCorrespondenceScans(rule.id, {});
          if (graphRes.signal) useBrowserStore.getState().setPeakSignalCache(rule.id, graphRes.signal);
          return;
        }
        const pooled = await scanEquivalentRegions(state, rule, scanSource, signal);
        if (Object.keys(pooled.summaries).length) {
          const specific = await scanUnsharedRegions(state, rule, scanSource, pooled, signal);
          if (!stillCurrent()) return;
          useBrowserStore.getState().setPeaksByRule(rule.id, [...pooled.peaks, ...specific]);
          useBrowserStore.getState().setCorrespondenceScans(rule.id, pooled.summaries);
          return;
        }
        const scanStarted = nowMs();
        const res = await scanPeaks(
          chrom, start, end, rule.minPeakWidth, rule.minReads,
          undefined, undefined,
          thresholds,
          singleDatasetId,
          Object.keys(readIdsByDataset).length > 0 ? readIdsByDataset : undefined,
          scanSource,
          true,  // returnSignal for visualization
          analysisSampleSeed,
          scanDatasetIds,
          signal ? { signal } : undefined,
          undefined,
          undefined,
          Object.keys(readIdsByDataset).length > 0,
        );
        logPerfTiming('peak.scan', nowMs() - scanStarted, {
          ruleId: rule.id,
          source: rule.source,
          region: `${chrom}:${start}-${end}`,
          datasets: scanDatasetIds.length,
          loadedDatasets: loadedDatasetIds.length,
          peaks: res.peaks.length,
          reads: res.n_reads,
          serverMs: res.server_elapsed_ms,
          serverTimings: res.server_timings,
        }, 75);

        if (DEBUG) console.log(`=== Rule "${rule.name}" Results: ${res.peaks.length} peaks ===`);

        const peaks: import('../types').FirePeak[] = res.peaks.map((p: any) => ({
          start: p.start, end: p.end, index: p.index,
          layer: p.layer, score: p.score, threshold: p.threshold,
        }));
        // Panels at other loci get their own peaks, tagged with their chromosome.
        for (const w of otherLocusWindows(useBrowserStore.getState().panels, chrom, start, end)) {
          if (signal?.aborted) return;
          // The reads those panels show (strand, filters and focus applied).
          const active = useBrowserStore.getState().activeReadIds;
          const windowReadIds: Record<string, string[]> = {};
          for (const [ds, keys] of Object.entries(w.stateKeys)) {
            const ids = new Set(keys.flatMap(k => active[k] ?? []));
            if (ids.size > 0) windowReadIds[ds] = [...ids];
          }
          const windowDatasets = Object.keys(windowReadIds);
          if (windowDatasets.length === 0) continue;
          try {
            const other = await scanPeaks(
              w.chrom, w.start, w.end, rule.minPeakWidth, rule.minReads,
              undefined, undefined, thresholds,
              windowDatasets.length === 1 ? windowDatasets[0] : undefined,
              windowReadIds, scanSource, false, analysisSampleSeed, windowDatasets,
              signal ? { signal } : undefined,
              // A panel on another assembly is scanned on its reference.
              w.genome ?? null,
              undefined,
              true,
            );
            for (const p of other.peaks as Array<{ start: number; end: number; layer?: number; score?: number; threshold?: number }>) {
              // Where it overlaps the main view, the main scan's peaks stand;
              // where two windows overlap, the first's.
              if (!w.genome && w.chrom === chrom && p.start < end && p.end > start) continue;
              if (peaks.some(q => (q.genome ?? null) === (w.genome ?? null) && sameChrom(q.chrom ?? chrom, w.chrom) && p.start < q.end && p.end > q.start)) continue;
              peaks.push({ start: p.start, end: p.end, index: 0, layer: p.layer, score: p.score, threshold: p.threshold, chrom: w.chrom,
                ...(w.genome ? { genome: w.genome } : {}) });
            }
          } catch (err) {
            if (err instanceof DOMException && err.name === 'AbortError') return;
            console.warn(`Scan of ${w.chrom}:${w.start}-${w.end} failed:`, err);
          }
        }

        if (!stillCurrent()) return;
        // Keep the historical signal cache without writing peaks twice. The
        // FireTrack now renders rule peaks from peaksByRule below.
        if (rule.source === 'accessibility' || rule.source === 'fire') {
          useBrowserStore.setState({ fireSignal: res.signal ?? [], fireTrackType: 'none' });
        }
        useBrowserStore.getState().setPeaksByRule(rule.id, peaks);
        useBrowserStore.getState().setCorrespondenceScans(rule.id, pooled.summaries);
        // Cache signal for visualization in PeakDetectionPanel
        if (res.signal) {
          useBrowserStore.getState().setPeakSignalCache(rule.id, res.signal);
        }
        return;
      }

      // Signal-based sources: fetch signal array, detect peaks
      let signalValues: number[] | undefined;

      if (rule.source.startsWith('track:')) {
        const trackIdx = parseInt(rule.source.split(':')[1], 10);
        const res = await getTrackData(trackIdx, chrom, start, end, 2000);
        signalValues = res.values;
      } else if (rule.source.startsWith('annot:')) {
        const typeName = rule.source.split(':').slice(1).join(':');
        const datasetId = scanDataset?.id;
        if (!datasetId) return;
        const annotFiles = useBrowserStore.getState().annotationFiles;
        const activeTypes = annotFiles.filter(f => f.active).flatMap(f => f.annotationTypes ?? []);
        if (!activeTypes.some(t => t.name === typeName)) {
          useBrowserStore.getState().setError(`Annotation type "${typeName}" not found in active files.`);
          return;
        }
        const res = await getAnnotationProfile(chrom, start, end, datasetId, [typeName], 2000);
        signalValues = res.profiles?.[typeName];
      } else if (rule.source === 'profile:mod') {
        signalValues = profileFor(scanDataset?.id)?.mod;
      } else if (rule.source === 'profile:fire') {
        signalValues = profileFor(scanDataset?.id)?.fire;
      } else if (rule.source.startsWith('profile:rule:')) {
        const colormapRuleId = rule.source.split(':').slice(2).join(':');
        signalValues = profileFor(scanDataset?.id)?.rules?.[colormapRuleId];
      } else if (rule.source === 'fire_signal') {
        signalValues = useBrowserStore.getState().fireSignal;
      } else {
        useBrowserStore.getState().setError(`Peak rule "${rule.name}": its source "${rule.source}" can't be scanned.`);
        return;
      }

      if (!stillCurrent()) return;
      if (!signalValues || signalValues.length < 3) {
        if (DEBUG) console.warn('No signal data for', rule.source);
        return;
      }

      // Cache signal for visualization before detecting peaks
      useBrowserStore.getState().setPeakSignalCache(rule.id, signalValues);

      const res = await detectSignalPeaks(signalValues, chrom, start, end, rule.name, {
        minWidth: rule.minPeakWidth,
        thresholdValue: rule.thresholds[3],
      });
      const peaks = res.peaks.map((p: any) => ({
        start: p.start, end: p.end, index: 0,
        score: p.score, threshold: p.threshold, layer: 0,
      }));
      if (!stillCurrent()) return;
      useBrowserStore.getState().setPeaksByRule(rule.id, peaks);
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return;
      console.error(`Scan failed for rule "${rule.name}":`, err);
    }
  }, [chrom, start, end, datasets, collectScanReadIds, analysisSampleSeed]);

  // Combined scan: scan all enabled non-custom rules in parallel
  const handleScanPeaks = useCallback(async (signal?: AbortSignal) => {
    if (datasets.length === 0) return;
    const state = useBrowserStore.getState();
    if (signal?.aborted) return;
    if (state.peaksLocked) {
      if (DEBUG) console.log('[Scan peaks] Skipped because peaks are locked');
      return;
    }
    const rulesToScan = state.peakRules.filter(r => r.enabled && isScannedRule(r));
    if (rulesToScan.length === 0) return;

    setScanning(true);
    useLiveJobs.setState({ scanning: true });
    setScanStopped(null);
    try {
      const scans = Promise.all(rulesToScan.map(r => scanPeaksForRule(r.id, signal)));
      // A cancelled scan stops showing "Scanning peaks..." at once, whatever request it still waits on (its results
      // are for a view or scope that is gone, and are dropped when they arrive).
      await (signal ? Promise.race([scans, new Promise<void>(resolve => {
        if (signal.aborted) resolve(); else signal.addEventListener('abort', () => resolve(), { once: true });
      })]) : scans);
    } finally {
      setScanning(false);
      useLiveJobs.setState({ scanning: false });
    }
  }, [scanPeaksForRule, datasets]);

  // Auto-scan peaks when reads are loaded (new viewport)
  const handleScanPeaksRef = useRef(handleScanPeaks);
  useEffect(() => { handleScanPeaksRef.current = handleScanPeaks; }, [handleScanPeaks]);
  useEffect(() => {
    registerScanRunner(() => handleScanPeaksRef.current());
    return () => registerScanRunner(null);
  }, []);

  const lastScanRegionRef = useRef<string>('');
  // endWork: a headless render waits for the job (it recolours footprints) from scheduling to its result (utils/renderWork).
  type AutoScanJob = { key: string; controller: AbortController; timer: ReturnType<typeof setTimeout> | null; idle: number | null; endWork: () => void };
  const autoScanRef = useRef<AutoScanJob | null>(null);
  const cancelAutoScan = useCallback(() => {
    const job = autoScanRef.current;
    if (!job) return;
    job.controller.abort();
    if (job.timer) clearTimeout(job.timer);
    if (job.idle !== null) {
      const w = window as unknown as { cancelIdleCallback?: (handle: number) => void };
      w.cancelIdleCallback?.(job.idle);
    }
    job.endWork();
    autoScanRef.current = null;
  }, []);
  useEffect(() => cancelAutoScan, [cancelAutoScan]); // on unmount

  useEffect(() => {
    if (datasets.length === 0) return;
    if (peaksLocked) {
      cancelAutoScan();
      if (DEBUG) console.log('[AutoScan Effect] Skipped: peaks are locked');
      return;
    }

    // Check if any non-custom enabled rules need scanning (no peaks yet)
    const state = useBrowserStore.getState();
    // Panels at other loci are scanned with the main view; one moving rescans.
    // (Its datasets are part of the key; so is a window going away, whose peaks must go too.)
    // Whether a window's reads have loaded is part of it: a window scanned
    // before its reads arrived was skipped and is scanned once they do.
    const otherLociKey = otherLocusWindows(panels, chrom, start, end)
      .map(w => {
        const keys = Object.values(w.stateKeys).flat();
        const loaded = keys.some(k => (activeReadIds[k]?.length ?? 0) > 0) ? 'r' : '-';
        const strands = panels.filter(p => keys.includes(p.stateKey ?? p.datasetId ?? '') && p.viewportOverride).map(p => p.strand ?? '').sort().join('');
        return `${w.genome ? `${w.genome}|` : ''}${w.chrom}:${w.start}-${w.end}[${[...w.datasetIds].sort().join(',')}${strands}]${loaded}`;
      }).join(';');
    const lastScan = lastScanRegionRef.current;
    const correspondenceKey = JSON.stringify(state.peakRules.filter(r => r.source === 'matched').map(r => state.peaksByRule[r.id]));
    const needsScan = state.peakRules.some(r =>
      r.enabled && isScannedRule(r) && !(state.peaksByRule[r.id]?.length > 0)
    ) || !lastScan.includes(`:maps=${correspondenceKey}:others=`)
      || (lastScan.includes(':others=') ? !lastScan.endsWith(`:others=${otherLociKey}`) : otherLociKey !== '');

    const ordinarySelection = hasOrdinaryPeakSelection(state);
    if (dynamicClustering || ordinarySelection) cancelAutoScan(); // don't replace peaks now
    if (!needsScan || dynamicClustering || ordinarySelection) {
      if (DEBUG) console.log(`[AutoScan Effect] Skipped: needsScan=${needsScan}, dynamicClustering=${dynamicClustering}, selectedPeaks=${selectedPeaks.size}`);
      return;
    }

    const datasetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
    const autoScanKeyMap = getStateKeyMap(selectedDatasets, panels, datasets);

    const loadedDatasetIds = datasetIds.filter(id => {
      const sks = autoScanKeyMap[id] || [id];
      return sks.some(sk => (activeReadIds[sk]?.length || 0) > 0);
    });
    const loadedCount = loadedDatasetIds.length;
    if (loadedCount === 0) {
      cancelAutoScan(); // a scan for the previous view is stale now
      return;
    }

    const ruleKeys = state.peakRules.filter(r => r.enabled && isScannedRule(r)).map(r => r.id).join(',');
    const loadedKey = loadedDatasetIds.slice().sort().join(',');
    const regionKey = `${chrom}:${start}-${end}:${datasetIds.length}ds:loaded=${loadedKey}:${ruleKeys}:maps=${correspondenceKey}:others=${otherLociKey}`;

    if (lastScanRegionRef.current === regionKey) return;
    // Already scheduled or scanning this region: let it finish. (A scan's own
    // updates re-run this effect; cancelling then would mean it never lands.)
    if (autoScanRef.current?.key === regionKey) return;
    cancelAutoScan();

    const controller = new AbortController();
    const job: AutoScanJob = { key: regionKey, controller, timer: null, idle: null, endWork: beginRenderWork() };
    autoScanRef.current = job;
    // A headless render never navigates, so it doesn't wait out a pan (the render waits for the scan itself).
    const debounceMs = window.__FIBERBROWSER_RENDER_MODE ? 0 : (datasetIds.length > 1 ? 1200 : 900);
    job.timer = setTimeout(() => {
      const run = () => {
        if (controller.signal.aborted) return;
        if (DEBUG) console.log(`Auto-scanning peaks for ${regionKey}`);
        // An automatic scan has a time budget: one the server can't answer in time (busy with other work) stops,
        // so "Scanning peaks..." never stays up. It is not retried automatically for this view (no loop of
        // minute-long attempts); Scan runs it again.
        let disarm: (() => void) | null = null;
        // Wait for visible reads to paint and settle (readsOnly=true so background status/activity/
        // checkpoint/copilot polling never starves initial-load auto peak scanning).
        // A headless render whose read view is never drawn (a graph host only) gives up instead of waiting out its
        // timeout, and has no automatic scan, as before 3.1.6.
        waitForViewIdle(controller.signal, true, window.__FIBERBROWSER_RENDER_MODE ? RENDER_SCAN_PAINT_WAIT_MS : undefined)
          .then(idle => {
            if (controller.signal.aborted) return;
            if (!idle) { lastScanRegionRef.current = regionKey; return; }
            disarm = armScanBudget(controller, () => {
              console.warn(`Automatic peak scan of ${chrom}:${start}-${end} stopped after ${AUTO_SCAN_BUDGET_MS / 1000} s; press Scan to run it.`);
              lastScanRegionRef.current = regionKey;
              setScanStopped(scanStoppedNote());
            });
            return handleScanPeaksRef.current(controller.signal);
          })
          .then(() => {
            if (controller.signal.aborted) return;
            lastScanRegionRef.current = regionKey; // scanned: don't repeat for this view
          })
          .catch(() => { /* failed: leave the region unscanned so it is retried */ })
          .finally(() => {
            disarm?.();
            if (autoScanRef.current === job) autoScanRef.current = null;
            job.endWork();
          });
      };
      const w = window as unknown as { requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number };
      if (w.requestIdleCallback) job.idle = w.requestIdleCallback(run, { timeout: 2500 });
      else run();
    }, debounceMs);
  }, [chrom, start, end, activeReadIds, datasets, selectedDatasets, panels, peakRules, peaksByRule, selectedPeaks, dynamicClustering, peaksLocked]);

  // Listen for re-scan requests from PeakDetectionPanel
  const scanPeaksForRuleRef = useRef(scanPeaksForRule);
  useEffect(() => { scanPeaksForRuleRef.current = scanPeaksForRule; }, [scanPeaksForRule]);

  useEffect(() => {
    const handler = (e: Event) => {
      const ruleId = (e as CustomEvent).detail?.ruleId;
      if (ruleId) {
        scanPeaksForRuleRef.current(ruleId);
      } else {
        // Re-scan all enabled non-custom rules
        handleScanPeaksRef.current();
      }
    };
    window.addEventListener('fiberhmm:rescan-rule', handler);
    return () => window.removeEventListener('fiberhmm:rescan-rule', handler);
  }, []);

  // Sync peaks to backend for Jupyter API access after navigation settles.
  // Empty peak sets intentionally use one stable key, so panning across an
  // empty/default state does not POST to Jupyter on every viewport change.
  const peakSyncTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const peakSyncIdleRef = useRef<number | null>(null);
  const lastPeakSyncKeyRef = useRef<string>('');
  const pendingPeakSyncKeyRef = useRef<string>('');
  useEffect(() => {
    const state = useBrowserStore.getState();
    const allPeaks = state.getAllPeaks();
    const selectedKey = Array.from(selectedPeaks).sort((a, b) => a - b).join(',');
    const peakKey = allPeaks.length === 0
      ? `empty:selected=${selectedKey}`
      : `${chrom}:${allPeaks
        .map(p => `${p.ruleId ?? ''}:${p.index}:${p.start}-${p.end}:${p.layer ?? 0}:${selectedPeaks.has(p.index) ? 1 : 0}`)
        .join('|')}`;

    if (lastPeakSyncKeyRef.current === peakKey) {
      return;
    }
    pendingPeakSyncKeyRef.current = peakKey;

    if (peakSyncTimerRef.current) clearTimeout(peakSyncTimerRef.current);
    if (peakSyncIdleRef.current !== null) {
      const w = window as unknown as { cancelIdleCallback?: (handle: number) => void };
      if (w.cancelIdleCallback) w.cancelIdleCallback(peakSyncIdleRef.current);
      else clearTimeout(peakSyncIdleRef.current);
      peakSyncIdleRef.current = null;
    }

    peakSyncTimerRef.current = setTimeout(() => {
      const run = () => {
        if (pendingPeakSyncKeyRef.current !== peakKey) return;
        lastPeakSyncKeyRef.current = peakKey;
        pendingPeakSyncKeyRef.current = '';
        void syncPeaksToBackend();
      };
      const w = window as unknown as {
        requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      };
      peakSyncIdleRef.current = w.requestIdleCallback
        ? w.requestIdleCallback(run, { timeout: 3000 })
        : window.setTimeout(run, 0);
    }, 1500);

    return () => {
      if (peakSyncTimerRef.current) clearTimeout(peakSyncTimerRef.current);
      if (peakSyncIdleRef.current !== null) {
        const w = window as unknown as { cancelIdleCallback?: (handle: number) => void };
        if (w.cancelIdleCallback) w.cancelIdleCallback(peakSyncIdleRef.current);
        else clearTimeout(peakSyncIdleRef.current);
        peakSyncIdleRef.current = null;
      }
      if (pendingPeakSyncKeyRef.current === peakKey) {
        pendingPeakSyncKeyRef.current = '';
      }
    };
  }, [peaksByRule, selectedPeaks, chrom, syncPeaksToBackend]);

  // Debounced viewport snapshot — push history entry 500ms after navigation settles.
  // _historyPaused (set for 600ms after undo/redo) suppresses the push so redo isn't broken.
  const navSnapshotTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const prevViewportRef = useRef<string>('');
  const lastStableViewportSnapshotRef = useRef<SerializedState | null>(null);
  const pendingViewportStartSnapshotRef = useRef<SerializedState | null>(null);
  useEffect(() => {
    const key = `${chrom}:${start}-${end}`;
    if (suppressViewportSnapshotKey.current === key) {
      if (navSnapshotTimer.current) {
        clearTimeout(navSnapshotTimer.current);
        navSnapshotTimer.current = null;
      }
      pendingViewportStartSnapshotRef.current = null;
      prevViewportRef.current = key;
      lastStableViewportSnapshotRef.current = serializeState(useBrowserStore.getState());
      suppressViewportSnapshotKey.current = null;
      return;
    }
    if (prevViewportRef.current === key || prevViewportRef.current === '') {
      prevViewportRef.current = key;
      if (!navSnapshotTimer.current) {
        lastStableViewportSnapshotRef.current = serializeState(useBrowserStore.getState());
      }
      return;
    }
    if (!navSnapshotTimer.current) {
      pendingViewportStartSnapshotRef.current = lastStableViewportSnapshotRef.current;
    }
    prevViewportRef.current = key;
    if (navSnapshotTimer.current) clearTimeout(navSnapshotTimer.current);
    navSnapshotTimer.current = setTimeout(() => {
      const store = useBrowserStore.getState();
      if ((store._historyStack?.length ?? 0) === 0 && pendingViewportStartSnapshotRef.current) {
        store.pushSerializedSnapshot('Before navigation', pendingViewportStartSnapshotRef.current, { kind: 'navigation' });
      }
      const top = store._historyStack[store._historyPointer];
      // Wheel navigation and panel moves may already have recorded the settled view.
      const settled = serializeState(store);
      if (top?.kind === 'navigation' && onlyDerivedHistoryChange(top.state, settled)) {
        store.foldIntoCurrentSnapshot(settled);
      } else if (!top || !sameHistoryState(top.state, settled)) {
        store.pushSnapshot(`Navigate to ${formatCoordinates(chrom, start, end)}`, { kind: 'navigation' });
      }
      lastStableViewportSnapshotRef.current = serializeState(useBrowserStore.getState());
      pendingViewportStartSnapshotRef.current = null;
      navSnapshotTimer.current = null;
    }, 500);
    return () => { if (navSnapshotTimer.current) clearTimeout(navSnapshotTimer.current); };
  }, [chrom, start, end, suppressViewportSnapshotKey]);

  // Enable keyboard shortcuts
  const toggleShortcutsModal = useCallback(() => setShowShortcuts(v => !v), []);
  // While Export is open, keys belong to it, not the view behind (other dialogs say aria-modal).
  useKeyboardShortcuts({ onScanPeaks: handleScanPeaks, onToggleShortcutsModal: toggleShortcutsModal, modalOpen: showExportPanel || showExportDataDialog });
  // Which workspace fills the window (features/plots/workspace): the reads, or Plots over them.
  const workspaceView = useWorkspaceStore(st => st.view);
  const plotsView = workspaceView !== 'browser';
  // The two export dialogs are never open together (one Escape, one modal).
  const openExportFigure = useCallback(() => { setShowExportDataDialog(false); setShowExportPanel(true); }, []);
  const openExportData = useCallback(() => { setShowExportPanel(false); setShowExportDataDialog(true); }, []);
  useAppCommand('export-figure', () => { if (isRenderMode) return false; openExportFigure(); return true; });
  // Export data… (File > Export Data…, the command palette, ⌘⇧E in the web browser too).
  useAppCommand('export-data', () => { if (isRenderMode) return false; openExportData(); return true; });
  useEffect(() => {
    if (isRenderMode) return;
    const onKey = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || !event.shiftKey || event.altKey || event.key.toLowerCase() !== 'e') return;
      event.preventDefault();
      openExportData();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [isRenderMode, openExportData]);
  useAppCommand('keyboard-shortcuts', () => { setShowShortcuts(true); return true; });

  // Build peak regions from selected indices
  // Reads the store when called, so a selection or mode set just before
  // (Copilot, the tour, a cluster rule) is what gets clustered.
  // The same regions the toolbar's "Applies to" plans with (utils/clusterTargets.ts).
  const getSelectedPeakRegions = useCallback(() => selectedClusterPeakRegions(useBrowserStore.getState()), []);

  const layerFromSortTerm = useCallback((term: ClusterFeatureRuleTerm | undefined): string | null | undefined => {
    if (!term) return undefined;
    if (term.source === 'label_rule') {
      const targets = term.rule?.targetLayers ?? [];
      return targets.length === 1 ? targets[0] || null : undefined;
    }
    if (term.source === 'footprint_group') return term.group?.layer ?? null;
    return term.layer ?? null;
  }, []);

  // Size, conditions, quality gates and a labeling rule's nucleosome conditions (actions/ruleTermPayload.ts).
  const rulePayloadFromSortTerm = useCallback((term: ClusterFeatureRuleTerm | undefined) => ruleTermPayload(term), []);

  const transcriptionStateFromTerm = useCallback((term: ClusterFeatureRuleTerm | undefined): TranscriptionStateRuleKind | null => {
    if (term?.source !== 'transcription_state') return null;
    return normalizeTranscriptionStateRuleKind(term.transcriptionState);
  }, []);

  const geneIdsForAnalysisRule = useCallback((rule: Pick<AnalysisSortRule | AnalysisFilterRule, 'scope'>): string[] => {
    const scope = normalizeAnalysisRuleScope(rule.scope);
    if (scope.kind === 'gene') {
      if (scope.geneId) {
        const match = selectedGenes.find(gene => gene.id === scope.geneId);
        if (match) return [match.id];
      }
      if (scope.geneName) {
        const match = selectedGenes.find(gene => (gene.name || '').toLowerCase() === scope.geneName!.toLowerCase());
        if (match) return [match.id];
      }
      if (selectedGenes[0]?.id) return [selectedGenes[0].id];
      return scope.geneId ? [scope.geneId] : [];
    }
    return selectedGenes.map(gene => gene.id).filter(Boolean);
  }, [selectedGenes]);

  // Each clustering run's number: a run's results apply only while it is the latest.
  const clusterRunRef = useRef(0);
  useEffect(() => () => cancelProgressiveAnalysis(), []);

  // Clustering handler
  const handleCluster = useCallback(async (rawClusterOpts?: UiClusterOptions | unknown) => {
    const clusterOpts: UiClusterOptions | undefined =
      rawClusterOpts && typeof rawClusterOpts === 'object' && ('skipPreview' in rawClusterOpts || 'fullPopulation' in rawClusterOpts)
        ? (rawClusterOpts as UiClusterOptions)
        : undefined;
    cancelProgressiveAnalysis();
    // Current values, not this render's: Copilot and the tour set the method,
    // K or selection just before calling this.
    const {
      datasets, selectedDatasets, panels, chrom, start, end, clusterK, clusterMethod,
      subnucleosomalThreshold, accessibilityThreshold, spanningOnly, analysisSampleCount,
      analysisSampleSeed, clusterFeatureRules,
    } = useBrowserStore.getState();
    if (datasets.length === 0) return;
    // Automatic safety checkpoint before replacing an existing clustering (scoped receipt, R12-M04).
    const clusterGuard = await guardDestructiveActionWithContext({
      reason: 'before_clustering_replace',
      name: 'Before replacing clustering',
      actionLabel: 'replace the current clustering',
      requireExistingClustering: true,
    });
    if (!clusterGuard.proceed) return;
    try {
    // This run's outcome replaces the last one's (beside the toolbar, not a global banner that outlives it).
    const resultRun = beginRun('cluster');
    // The plan the toolbar showed (utils/clusterTargets.ts clusterRunPlan: what the run clusters on, and which panels),
    // followed here: the Cluster tooltip, the Panels chip and this result line say what this run does (round 3, R6/B5).
    const referenceName = (genome: string | null) => (genome ? panelGenomeLabel(usePanelGenomeStore.getState().genomes[genome], genome) : (useBrowserStore.getState().currentGenome || 'the main genome'));
    const targetPlan = clusterRunPlan(useBrowserStore.getState(), referenceName);
    const report = clusterRunReporter(resultRun, targetPlan.advice);
    const { basis } = targetPlan;
    // The panels the run clusters show it (every kind of run; the K-means run narrows this to its windows below).
    setClusteringScope(targetPlan.rows.filter(r => r.inRun).flatMap(r => {
      const p = useBrowserStore.getState().panels.find(panel => panel.id === r.panelId);
      return p?.datasetId ? [p.stateKey ?? p.datasetId] : [];
    }));
    // Refused before any request (the feature path too) rather than clustering other panels than the targeted ones.
    if (basis.regions.length > 0 && targetPlan.refusal) {
      report('error', targetPlan.refusal);
      return;
    }
    const extensionRun = clusterBasisRunner(basis.kind);
    if (extensionRun) {
      const runId = ++clusterRunRef.current;
      setClusteringBusy(true);
      setClustering(true);
      try { await extensionRun(useBrowserStore.getState(), basis, report); }
      catch (error) { report('error', error instanceof Error ? error.message : String(error)); }
      finally { if (runId === clusterRunRef.current) { setClusteringBusy(false); setClustering(false); } }
      return;
    }
    if (basis.kind === 'matched') { report('error', 'This build cannot cluster linked regions.'); return; }
    useBrowserStore.setState({ clusterMatchedRun: null });
    // Combinatorial on selected features: the Accessibility panel's grouping code (utils/featureClustering.ts), so the
    // groups, names and colours are those of "Group reads by variant" / "Split by combination pattern".
    if (basis.kind === 'combinatorial') {
      const runId = ++clusterRunRef.current;
      setClusteringBusy(true);
      setClustering(true);
      try {
        const error = await clusterSelectedFeatures();
        if (runId === clusterRunRef.current) {
          if (error) report('error', error);
          else report('done', `${clusterRunHeadline(targetPlan).replace(/^Group reads/, 'Grouped the reads')}.`);
        }
      } finally {
        if (runId === clusterRunRef.current) { setClusteringBusy(false); setClustering(false); }
      }
      return;
    }

    const datasetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
    const peakRegions = [...basis.regions];

    if (peakRegions.length === 0) {
      report('error', `Nothing to cluster on: select peaks in the peak track${basis.unused ? ` (${basis.unused})` : ''}.`);
      return;
    }

    // Only filter reads when there's an explicit user-specified filter
    // (cluster focus or filteredReadIds). Previously this used activeReadIds
    // which was the *display sample*, causing clustering to ignore the
    // reads that got sampled out.
    const state = useBrowserStore.getState();
    const keyMap = getStateKeyMap(selectedDatasets, panels, datasets);
    const readIdsMap: Record<string, string[]> = {};
    let hasExplicitFilter = false;
    let hasClusterSubsetFilter = false;
    const selectedSourceClusters = new Set<number>();
    const focusedSourceClusters = new Set<number>();

    for (const dsId of datasetIds) {
      const stateKeys = keyMap[dsId] || [dsId];
      for (const sk of stateKeys) {
        const assignments = state.clusterAssignments[sk];
        // A read filter applies inside a cluster subset too: the subset's reads
        // that pass it (possibly none).
        const readFilter = state.filteredReadIds[sk];
        const passing = (ids: string[]) => (readFilter ? ids.filter(id => idSetHas(readFilter, [id], recordKey(id))) : ids);
        const skipClusterSubset = Boolean(clusterOpts?.fullPopulation);
        const selected = skipClusterSubset ? null : state.selectedClusters[sk];
        if (selected && selected.size > 0 && assignments) {
          const ids: string[] = [];
          for (const [readId, cluster] of Object.entries(assignments)) {
            if (selected.has(cluster)) ids.push(readId);
          }
          if (ids.length > 0) {
            readIdsMap[dsId] = passing(ids);
            hasExplicitFilter = true;
            hasClusterSubsetFilter = true;
            for (const cluster of selected) selectedSourceClusters.add(cluster);
            break;
          }
        }

        // Cluster focus: user drilled into specific clusters
        const focus = skipClusterSubset ? null : state.clusterFocus[sk];
        if (focus && focus.size > 0 && assignments) {
          const ids: string[] = [];
          for (const [readId, cluster] of Object.entries(assignments)) {
            if (focus.has(cluster)) ids.push(readId);
          }
          if (ids.length > 0) {
            readIdsMap[dsId] = passing(ids);
            hasExplicitFilter = true;
            hasClusterSubsetFilter = true;
            for (const cluster of focus) focusedSourceClusters.add(cluster);
            break;
          }
        }

        // Inside a subcluster branch, a plain Cluster run should retry that
        // branch, not jump back out to every read in the viewport (unless fullPopulation requested).
        const activeNode = state.activeClusterTreeNodeId
          ? state.clusterTreeNodes[state.activeClusterTreeNodeId]
          : null;
        if (!skipClusterSubset && !readIdsMap[dsId] && activeNode?.parentId && assignments && Object.keys(assignments).length > 0) {
          readIdsMap[dsId] = passing(Object.keys(assignments));
          hasExplicitFilter = true;
          break;
        }

        // Filtered read IDs: user applied a read filter
        const filter = state.filteredReadIds[sk];
        if (!readIdsMap[dsId] && filter && filter.size > 0) {
          readIdsMap[dsId] = Array.from(filter);
          hasExplicitFilter = true;
          break;
        }
      }
    }

    const modeCounts: Record<string, number> = {};
    for (const p of peakRegions) {
      const mode = p.mode || 'accessibility';
      modeCounts[mode] = (modeCounts[mode] || 0) + 1;
    }

    if (DEBUG) {
      const filterDesc = hasExplicitFilter
        ? `filtered to ${Object.values(readIdsMap).reduce((n, ids) => n + ids.length, 0)} reads across ${Object.keys(readIdsMap).length} datasets`
        : 'all working set reads';
      console.log(`Clustering ${datasetIds.length} dataset(s) with method=${clusterMethod}, k=${clusterK}, ${peakRegions.length} peaks, ${filterDesc}`);
      console.log(`  Peak modes: ${JSON.stringify(modeCounts)}`);
      console.log(`  Peak regions (absolute): ${peakRegions.map(p => `${p.start}-${p.end}`).join(', ')}`);
    }

    const sourceClusterIds = [...(selectedSourceClusters.size > 0 ? selectedSourceClusters : focusedSourceClusters)]
      .sort((a, b) => a - b);
    // Subclustering branches the active node ATOMICALLY (see commitSubcluster).
    // No detach-to-null before the async backend call, so a React re-render
    // can't re-apply the parent and let the result mirror back into it.
    const subclusterRun = hasClusterSubsetFilter;

    // The same windows "Applies to" plans with (utils/clusterTargets.ts): a cluster subset, a read filter, a split
    // panel's own reads (the panel itself stays out of the request). When fullPopulation is requested (finishing
    // full clustering from a preview), ignore preview cluster focus/selection so the full working set is clustered.
    const windowPlanState = clusterOpts?.fullPopulation
      ? { ...state, selectedClusters: {}, clusterFocus: {} }
      : state;
    const clusterWindows: Array<Omit<ClusterWindow, 'panel'> & { peak_regions?: Array<{ start: number; end: number; mode?: string }> }>
      = sharedClusterWindows(windowPlanState, datasetIds).map(({ panel: _panel, ...view }) => view);
    // One reference per run: peaks on two assemblies are refused, panels on
    // another reference than the peaks' are left out (clusterReferenceScope).
    const referenceScope=clusterReferenceScope(state,clusterWindows,peakRegions,referenceName);
    // A panel on a contig of its own (utils/panelExtensions.ts traits) says what that means here.
    const hints=new Set(clusterWindows.map(view=>panelTraits(panels.find(p=>(p.stateKey??p.datasetId)===view.result_key)).clusterScopeHint).filter(Boolean));
    const altHint=[...hints].map(h=>` ${h}`).join('');
    if(!referenceScope.ok){
      report('error',referenceScope.message+altHint);
      return;
    }
    // What was left out, as "Applies to" said it (the long reference note stays for refusals).
    const leftOutRows=targetPlan.rows.filter(r=>r.reason&&!r.inRun&&r.shortReason!=='no reads pass the filter'&&r.shortReason!=='no reads');
    const scopeNotes=referenceScope.note
      ?[leftOutRows.length?`Not clustered: ${leftOutRows.map(r=>`${r.short} (${r.reason})`).join('; ')}.`:referenceScope.note+altHint]:[];
    if(referenceScope.leftOut.length>0){
      for(const view of referenceScope.leftOut){
        clusterWindows.splice(clusterWindows.indexOf(view),1);
        if(!clusterWindows.some(other=>other.dataset_id===view.dataset_id)){
          datasetIds.splice(datasetIds.indexOf(view.dataset_id),1);
          delete readIdsMap[view.dataset_id];
        }
      }
    }
    // Only the run's reference's peaks (a peak in a panel on another assembly isn't one of them).
    peakRegions.splice(0,peakRegions.length,...referenceScope.peaks);
    if(peakRegions.length===0){
      report('error','Select or draw peaks in one of the panels to cluster them together.');
      return;
    }
    // Stored with their reference, so the cluster charts use the peaks of the panel they plot.
    const runGenome=referenceScope.genome;
    const runPeakRegions=runGenome?peakRegions.map(p=>({...p,genome:runGenome})):peakRegions;
    const filteredToNothing=clusterWindows.filter(view=>view.read_ids?.length===0);
    if(filteredToNothing.length>0){
      for(const view of filteredToNothing)clusterWindows.splice(clusterWindows.indexOf(view),1);
      if(clusterWindows.length===0){
        report('error','No reads pass the read filter, so there is nothing to cluster. Clear the filter to cluster every read.');
        return;
      }
    }
    // Datasets whose every panel is filtered to nothing aren't clustered.
    // (A graph host's folded members of other datasets are windows too: their datasets join the run.)
    const windowDatasets=[...new Set(clusterWindows.map(view=>view.dataset_id))];
    const runDatasetIds=[...new Set([...(filteredToNothing.length>0?datasetIds.filter(id=>clusterWindows.some(view=>view.dataset_id===id)):datasetIds),...windowDatasets])];
    // Panels at other loci: each window gets its own matched peaks (see
    // alignWindowPeaks); the shared list is their offsets from the main start.
    let requestPeaks: Array<{ start: number; end: number; mode?: string }> = peakRegions.map(({ start: s, end: e, mode }) => ({ start: s, end: e, mode }));
    // On a panel's own reference the request names the first window's locus
    // (the main locus is a chromosome of the main assembly) and that reference.
    const requestLocus=clusterRequestLocus({chrom,start,end},clusterWindows,runGenome);
    // Each window's own matched peaks (kept for the cluster charts of that panel).
    let windowPeaks: Record<string, Array<{ start: number; end: number; mode?: string }>> | null = null;
    const atOtherLoci=clusterWindows.some(view=>view.chrom!==chrom||view.start!==start||view.end!==end);
    if (basis.scope === 'whole-view') {
      windowPeaks = Object.fromEntries(clusterWindows.map(view => [view.result_key, [wholeViewRegion(view, peakRegions[0].mode)]]));
      for (const view of clusterWindows) view.peak_regions = windowPeaks[view.result_key];
      requestPeaks = [wholeViewRegion(requestLocus, peakRegions[0].mode)];
    } else if(atOtherLoci){
      const aligned=alignWindowPeaks(clusterWindows,peakRegions,chrom);
      if(!aligned){
        report('error','Select or draw peaks in one of the panels to cluster them together.');
        return;
      }
      for(const view of clusterWindows)Object.assign(view,{peak_regions:aligned.byWindow[view.result_key]});
      windowPeaks=aligned.byWindow;
      const first=clusterWindows[0];
      requestPeaks=aligned.byWindow[first.result_key].map(p=>({...p,start:requestLocus.start+(p.start-first.start),end:requestLocus.start+(p.end-first.start)}));
      if(aligned.note)scopeNotes.push(aligned.note);
    }
    // Said with the run's result (what was left out), not before it as an error.
    const windowChroms=[...new Set(clusterWindows.map(view=>view.chrom))];
    // Preserve the established extra_chroms path for aligned haplotype views.
    // Explicit window queries only extend it to independently moved windows.
    // Windows at other loci always go explicitly: each is read at its own
    // peaks, coordinates and genomic context.
    const useExistingChromPath=basis.scope !== 'whole-view'&&!runGenome&&!atOtherLoci&&filteredToNothing.length===0&&clusterWindows.length>0&&windowChroms.includes(chrom)
      &&clusterWindows.every(view=>view.result_key===view.dataset_id&&view.start===start&&view.end===end&&!view.read_ids&&!view.exact_read_ids&&!view.filter_groups&&!('strand' in view)&&!view.lift_hap)
      &&datasetIds.every(id=>windowChroms.every(c=>clusterWindows.some(view=>view.dataset_id===id&&view.chrom===c)))
      // (A panel's hidden reads under its own key: its window must go, so they stay out of its fit.)
      &&datasetPathKeepsHiddenReads(clusterWindows,useReadActionsStore.getState().excludedReadIds);
    const extraChroms=useExistingChromPath?windowChroms.filter(value=>value!==chrom):undefined;

    // The branch and chromosome this run belongs to: results that arrive after
    // the user switched branch, moved to another chromosome or started another
    // run would land on the wrong branch, so they are dropped.
    const runId = ++clusterRunRef.current;
    // One label space for every panel this fit labels (preview and refit): they share one cluster order. (A run over
    // some panels while others show an earlier fit on the same features takes that fit's numbers and space below.)
    let runLabelSpace = newLabelSpace('fit');
    // The features this fit is computed from: a fit on the model's features is matched to the model's numbers.
    const runSignature = fitSignature({ chrom, genome: runGenome, peaks: runPeakRegions,
      rules: clusterFeatureRules ?? [], method: clusterMethod, subnucleosomalThreshold, accessibilityThreshold,
      windows: windowPeaks ? clusterWindows.map(view => ({ chrom: view.chrom, peaks: windowPeaks![view.result_key] ?? [] })) : null });
    // The reference (the model's fit, shown in panels this run leaves out): the server numbers the fit after it.
    const runReference = subclusterRun ? null
      : referenceForRun(useBrowserStore.getState(), clusterWindows.map(w => w.result_key), runSignature);
    let startBranch = useBrowserStore.getState().activeClusterTreeNodeId;
    // Where every clustered panel is (its locus, reference and state key): a
    // panel moved elsewhere meanwhile (Each panel navigates: the main locus
    // doesn't move) must not get the old locus's clusters.
    const runViews = captureRunViews(useBrowserStore.getState(), clusterWindows.map(view => view.result_key));
    let original = useBrowserStore.getState();
    const sourcesAtStart: Record<string, Record<string, number> | undefined> = Object.fromEntries(
      clusterWindows.map(v => [v.result_key, original.clusterAssignments[v.result_key]]),
    );
    const modelSigAtStart = original.clusterModelSignature;
    let pinsAtStart = useReadActionsStore.getState().pinnedReadIds;
    let excludedAtStart = useReadActionsStore.getState().excludedReadIds;
    let fitCohortKeysAtStart: Record<string, string> = Object.fromEntries(
      clusterWindows.map(v => [v.dataset_id, dynamicFitCohortKey(original, v.dataset_id, pinsAtStart)]),
    );
    // When explicit viewports are sent (!useExistingChromPath), the backend scopes each panel solely by
    // view.read_ids (ignoring dataset-level readIdsMap); only the single-chrom legacy path uses readIdsMap.
    const windowFullScope = (view: (typeof clusterWindows)[number]) =>
      view.read_ids ?? (useExistingChromPath && hasExplicitFilter ? readIdsMap[view.dataset_id] : undefined);
    const buildPreviewSnapshot = (st: ReturnType<typeof useBrowserStore.getState>, excl: typeof excludedAtStart) => {
      const pWindows = clusterWindows.map(view => ({ ...view,
        read_ids: displayedScope(
          st.activeReadIds[view.result_key],
          windowFullScope(view),
          st.activeReadKeys?.[view.result_key],
          Boolean(view.exact_read_ids),
        ),
        exact_read_ids: true,
      }));
      const pMeta = clusterWindows.map((v, idx) => {
        const panelObj = st.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === v.result_key);
        return {
          resultKey: v.result_key,
          datasetId: v.dataset_id,
          panelId: panelObj?.id ?? null,
          strand: panelObj?.strand ?? null,
          liftHap: panelObj?.liftHap ?? panelObj?.readSubset?.rule.liftHap ?? null,
          chrom: v.chrom,
          start: v.start,
          end: v.end,
          peaks: (windowPeaks?.[v.result_key] ?? requestPeaks),
          scopeDigest: scopeDigestOf(panelDisplayScope(st, excl, v.result_key)),
          fullScope: windowFullScope(v),
          exactScope: Boolean(v.exact_read_ids),
          displayedIds: pWindows[idx].read_ids,
        };
      });
      const pDescriptors = pWindows.map((view, i) => {
        const status = st.readTrackStatus?.[view.result_key];
        const isOrdinaryDatasetPanel = st.panels.some(
          p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === view.result_key,
        );
        const statusValid = Boolean(
          status
          && !status.stale
          && !status.fetchFailed
          && !status.zoomedOut
          && status.chrom === view.chrom
          && status.start === view.start
          && status.end === view.end,
        );
        const loadedEmpty = Boolean(statusValid && !status!.loading && status!.displayed === 0 && status!.working === 0);
        return {
          shown: view.read_ids,
          full: windowFullScope(clusterWindows[i]),
          status,
          isOrdinaryDatasetPanel,
          statusValid,
          loadedEmpty,
        };
      });
      const ready = pDescriptors.length > 0
        && pDescriptors.every(d => (
          d.isOrdinaryDatasetPanel
            ? (d.statusValid && !d.status!.loading)
            : (!d.status || (d.statusValid && !d.status.loading))
        ));
      const failedOrZoomedOut = pDescriptors.some(d => Boolean(d.status && (d.status.fetchFailed || d.status.zoomedOut)));
      return { pWindows, pMeta, pDescriptors, ready, failedOrZoomedOut };
    };
    let snap = buildPreviewSnapshot(original, excludedAtStart);
    // Child subcluster branches fit their full selected subcluster scope (branches do not run refill);
    // root clustering in "Displayed reads" mode (clusterPreparationCount === 0) requires finished,
    // current panel displays and never silently falls through to a full-dataset decode. When a panel
    // is still finishing a fresh pan/reload, wait briefly for it to settle before fitting.
    let displayedOnly = false;
    if (original.clusterPreparationCount === 0 && !subclusterRun) {
      if (!snap.ready && !snap.failedOrZoomedOut) {
        setClusteringScope(clusterWindows.map(view => view.result_key));
        setClusteringBusy(true);
        setClustering(true);
        const waitResult = await new Promise<'ready' | 'changed' | 'failed' | 'timeout'>(resolve => {
          let settled = false;
          let unsub: (() => void) | null = null;
          let timer: ReturnType<typeof setTimeout> | null = null;
          const finish = (outcome: 'ready' | 'changed' | 'failed' | 'timeout') => {
            if (settled) return;
            settled = true;
            if (timer !== null) clearTimeout(timer);
            unsub?.();
            resolve(outcome);
          };
          const check = () => {
            const st = useBrowserStore.getState();
            if (runId !== clusterRunRef.current || st.activeClusterTreeNodeId !== startBranch || st.chrom !== chrom || !runViewsStillCurrent(runViews, st)) {
              finish('changed');
              return;
            }
            const cur = buildPreviewSnapshot(st, useReadActionsStore.getState().excludedReadIds);
            if (cur.failedOrZoomedOut) {
              finish('failed');
              return;
            }
            if (cur.ready) {
              finish('ready');
            }
          };
          unsub = useBrowserStore.subscribe(check);
          timer = setTimeout(() => finish('timeout'), 15_000);
          check();
        });
        if (runId !== clusterRunRef.current) return;
        if (waitResult === 'changed') {
          setClusteringBusy(false);
          setClustering(false);
          report('error', 'The view or branch changed while waiting for reads to load. Cluster again here.');
          return;
        }
        original = useBrowserStore.getState();
        pinsAtStart = useReadActionsStore.getState().pinnedReadIds;
        excludedAtStart = useReadActionsStore.getState().excludedReadIds;
        fitCohortKeysAtStart = Object.fromEntries(
          clusterWindows.map(v => [v.dataset_id, dynamicFitCohortKey(original, v.dataset_id, pinsAtStart)]),
        );
        snap = buildPreviewSnapshot(original, excludedAtStart);
        if (waitResult !== 'ready' || !snap.ready) {
          setClusteringBusy(false);
          setClustering(false);
          report('error', 'Reads are still loading. Wait for the panels to finish loading to cluster displayed reads, or choose "Full run only".');
          return;
        }
      } else if (!snap.ready) {
        report('error', 'Reads are still loading. Wait for the panels to finish loading to cluster displayed reads, or choose "Full run only".');
        return;
      }
      if (snap.pDescriptors.every(d => d.shown.length === 0)) {
        setClusteringBusy(false);
        setClustering(false);
        report('error', 'No displayed reads are available to cluster at this view.');
        return;
      }
      displayedOnly = true;
    }
    const previewWindows = snap.pWindows;
    const initialPanelMeta = snap.pMeta;
    const previewDescriptors = snap.pDescriptors;
    const hasLoadedEmpty = previewDescriptors.some(d => d.loadedEmpty);
    const preview = !clusterOpts?.skipPreview && original.clusterPreparationCount != null && original.clusterPreparationCount > 0 && needsDisplayPreview(previewDescriptors.map(d => ({
      shown: d.shown,
      full: d.full,
      // Always reject stale/wrong-viewport/failed/zoomed-out tracks; when a loaded-empty sibling
      // participates, also require every non-empty sibling to have finished loading so obsolete IDs
      // from a same-locus refetch cannot trigger a preview.
      ready: d.status ? (d.statusValid && (!hasLoadedEmpty || !d.status.loading)) : undefined,
      loadedEmpty: d.loadedEmpty,
    })));
    const progressive = beginProgressiveAnalysis('cluster', clusterWindows.map(view => view.result_key), {
      subcluster: subclusterRun,
      displayedOnly,
    });
    const toolbarStagedRunId = `toolbar:${runId}:${typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`}`;
    let previewApplied = false;
    /** The preview's assignments: the refit's clusters take their numbers (utils/clusterLabelMatch). */
    let previewAssignments: Record<string, Record<string, number>> | null = null;
    let expectedBaseline = original;
    let expectedSources: Record<string, Record<string, number> | undefined> = { ...sourcesAtStart };
    let expectedModelSig = modelSigAtStart;
    let expectedScopeDigests: Record<string, string> = Object.fromEntries(
      initialPanelMeta.map(meta => [meta.resultKey, meta.scopeDigest]),
    );
    setClusteringScope(clusterWindows.map(view => view.result_key));
    setClusteringBusy(true);
    setClustering(true);
    try {
      for (const isPreview of preview ? [true, false] : [false]) {
      if (!progressive.current()) return;
      const sendExplicitDisplayWindows = isPreview || displayedOnly;
      const fitted = await clusterAllReads(
        requestLocus.chrom, requestLocus.start, requestLocus.end,
        requestPeaks as typeof peakRegions,
        clusterK,
        spanningOnly,
        runDatasetIds,
        clusterMethod,
        hasExplicitFilter ? readIdsMap : undefined,
        analysisSampleCount ?? undefined,
        subnucleosomalThreshold,
        accessibilityThreshold,
        sendExplicitDisplayWindows ? undefined : extraChroms,
        analysisSampleSeed,
        clusterFeatureRules,
        sendExplicitDisplayWindows ? previewWindows : useExistingChromPath?undefined:clusterWindows,
        { resolution: original.clusterResolution, panelGenome: runGenome, signal: progressive.signal,
          labelSpace: runLabelSpace, reference: runReference, isPreview,
          publish: false, stagedRunId: toolbarStagedRunId,
          ...(isPreview ? {} : {
            protectionToken: clusterGuard.protectionToken,
            expectedProjectId: clusterGuard.projectId,
            expectedGeneration: clusterGuard.workspaceGeneration,
          }) },
      );
      const revokeUncommittedStage = () => {
        if (fitted.staged_fit_id) {
          void rollbackCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
        }
      };
      if (fitted.stale) {
        report('error', 'Server dataset or clustering state changed while clustering ran, so its results were not applied. Cluster again here.');
        return;
      }
      // Matched to the reference by the server (its numbers, stored under its fit): the run joins the reference's
      // space, and no other numbering decision (preview numbers, preview carry-over) is applied after it.
      const matchedSpace = fitted.matched_label_space ?? null;
      if (matchedSpace) runLabelSpace = matchedSpace;
      // A refit after a preview keeps the preview's cluster numbers (colours, labels, profiles stay with their
      // molecules) when the numbers mean nothing; combinatorial labels are patterns and k-means numbers are
      // canonical (largest first), so both keep the server's numbers (a full-only run gives the same ones).
      // Compute any non-identity preview-matching permutation BEFORE server commit and send it with
      // commitStagedClusterFits so server and client store identical cluster numbers (Round 36 H2).
      const refineLabelMap = !matchedSpace && !isPreview && previewAssignments && refitTakesPreviewNumbers(clusterMethod, fitted)
        ? matchRefinedLabels(
            previewAssignments,
            Object.fromEntries(Object.entries(fitted.results).map(([k, r]) => [k, r.assignments ?? {}])),
          )
        : null;
      const commitLabelMap = refineLabelMap && [...refineLabelMap].some(([a, b]) => a !== b)
        ? Object.fromEntries(refineLabelMap)
        : undefined;
      const res: typeof fitted = refineLabelMap
        ? relabelClusterResponse(fitted, refineLabelMap)
        : fitted;

      if (DEBUG && res.timings) {
        console.log('Cluster backend timings:', res.timings);
      }

      const now = useBrowserStore.getState();
      if (runId !== clusterRunRef.current || !progressive.current()) {
        revokeUncommittedStage();
        return;  // a newer run replaces this one
      }
      if (now.activeClusterTreeNodeId !== startBranch || now.chrom !== chrom || (displayedOnly ? !runViewsStillCurrent(runViews, now) : !runViewsStillCurrent(runViews, now, 'loadedWindow'))) {
        revokeUncommittedStage();
        report('error','Clustering finished after the branch, chromosome or a clustered panel\'s locus changed, so its results were not applied. Cluster again here.');
        return;
      }
      const panelsCompatibleAt = (
        st: ReturnType<typeof useBrowserStore.getState>,
        checkUnmovedDisplayed: boolean,
      ) => {
        const curExcluded = useReadActionsStore.getState().excludedReadIds;
        return initialPanelMeta.every(meta => {
          const panelObj = st.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === meta.resultKey);
          const hasPanels = st.panels.some(p => p.contentType === 'dataset' && p.datasetId === meta.datasetId);
          const stillShown = Boolean(panelObj) || (meta.resultKey === meta.datasetId && !hasPanels);
          if (!stillShown) return false;
          if (panelObj && (
            panelObj.datasetId !== meta.datasetId
            || (meta.panelId && panelObj.id !== meta.panelId)
            || (panelObj.strand ?? null) !== meta.strand
            || (panelObj.liftHap ?? panelObj.readSubset?.rule.liftHap ?? null) !== meta.liftHap
          )) {
            return false;
          }
          if (scopeDigestOf(panelDisplayScope(st, curExcluded, meta.resultKey)) !== expectedScopeDigests[meta.resultKey]) {
            return false;
          }
          if (checkUnmovedDisplayed) {
            const locus = panelObj?.viewportOverride ?? { chrom: st.chrom, start: st.start, end: st.end };
            const panelMoved = locus.chrom !== meta.chrom || locus.start !== meta.start || locus.end !== meta.end;
            if (!panelMoved) {
              const curDisplayed = displayedScope(st.activeReadIds?.[meta.resultKey], meta.fullScope, st.activeReadKeys?.[meta.resultKey], meta.exactScope);
              if (curDisplayed.length !== meta.displayedIds.length || curDisplayed.some((id, idx) => id !== meta.displayedIds[idx])) {
                return false;
              }
            }
          }
          return true;
        });
      };
      const localEditsCleanAt = (st: ReturnType<typeof useBrowserStore.getState>) => (
        clusterWindows.every(v => st.clusterAssignments[v.result_key] === expectedSources[v.result_key])
        && st.clusterModelSignature === expectedModelSig
      );
      let reconciledCommittedFit = false;
      const requireStagedCommit = displayedOnly && !isPreview;
      if (requireStagedCommit) {
        const latestPins = useReadActionsStore.getState().pinnedReadIds;
        const cohortChangedDuringFit = (now.analysisSampleSeed || '') !== (analysisSampleSeed || '')
          || !analysisInputsStillCurrent(expectedBaseline, now, { checkTreeFocus: subclusterRun })
          || !panelsCompatibleAt(now, false)
          || clusterWindows.some(
            v => dynamicFitCohortKey(now, v.dataset_id, latestPins) !== fitCohortKeysAtStart[v.dataset_id],
          );
        if (cohortChangedDuringFit) {
          revokeUncommittedStage();
          report('error', 'Display cohort settings changed while displayed-only clustering was running, so its results were not applied. Cluster again here.');
          return;
        }
        if (!fitted.staged_fit_id) {
          report('error', 'Displayed-only clustering could not be staged on the server, so its results were not applied. Cluster again here.');
          return;
        }
      } else {
        if (!analysisInputsStillCurrent(expectedBaseline, now, { checkTreeFocus: subclusterRun }) || !localEditsCleanAt(now) || !panelsCompatibleAt(now, false)) {
          revokeUncommittedStage();
          report('error', 'Clustering settings, panel scope, or assignments changed while clustering ran, so its results were not applied. Cluster again here.');
          return;
        }
      }
      if (fitted.staged_fit_id) {
        let committed = false;
        let commitIndeterminate = false;
        try {
          committed = await commitStagedClusterFits(
            requestLocus.chrom,
            requestLocus.start,
            requestLocus.end,
            [fitted.staged_fit_id],
            { signal: progressive.signal, ...(commitLabelMap ? { labelMap: commitLabelMap } : {}) },
          );
        } catch (err) {
          commitIndeterminate = true;
          if (!progressive.signal.aborted && !(err instanceof DOMException && err.name === 'AbortError')) {
            committed = false;
          }
        }
        if (commitIndeterminate || !committed) {
          // Non-mutating receipt lookup followed by atomic server revocation/rollback whenever the
          // commit is not confirmed current: a non-mutating neverCommitted lookup alone cannot rule
          // out an in-flight delayed commit consuming the handle after cancellation (Round 27 H2).
          const receipt = await checkCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
          if (receipt.ok && receipt.committed) {
            committed = true;
            reconciledCommittedFit = true;
          } else if (receipt.ok && receipt.found && (receipt.rolledBack || receipt.revoked)) {
            if (progressive.signal.aborted) return;
            report('error', 'Clustering could not be committed because the server dataset state changed while it ran. Cluster again here.');
            return;
          } else {
            const rb = await rollbackCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
            if (!rb.resolved) {
              report('error', 'Clustering commit was interrupted and server state could not be verified or rolled back; refresh or cluster again to resync.');
              return;
            }
            if (progressive.signal.aborted) return;
            report('error', 'Clustering could not be committed because the workspace changed while it ran; staged state was rolled back.');
            return;
          }
        }
        if (!committed) {
          report('error', 'Clustering could not be committed because the server dataset state changed while it ran. Cluster again here.');
          return;
        }
        const postCommit = useBrowserStore.getState();
        // Full post-commit revalidation (Round 20 H3 / Round 35 H2): verify dataset, strand,
        // scope, read policy, sampling cohort, and local assignment ownership across ALL toolbar
        // clustering phases; allow coordinate moves only for displayed-only fits whose affected
        // panels still overlap their fitted peaks.
        const noLocalAssignmentEdits = localEditsCleanAt(postCommit);
        const postPins = useReadActionsStore.getState().pinnedReadIds;
        const cohortStillCompatible = analysisInputsStillCurrent(expectedBaseline, postCommit, { checkTreeFocus: subclusterRun })
          && (!requireStagedCommit || clusterWindows.every(v => dynamicFitCohortKey(postCommit, v.dataset_id, postPins) === fitCohortKeysAtStart[v.dataset_id]));
        const panelsStillCompatible = panelsCompatibleAt(postCommit, false);
        const exactView = postCommit.chrom === chrom && runViewsStillCurrent(runViews, postCommit);
        const allPanelsOverlapPeaks = initialPanelMeta.every(meta => {
          const panelObj = postCommit.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === meta.resultKey);
          const locus = panelObj?.viewportOverride ?? { chrom: postCommit.chrom, start: postCommit.start, end: postCommit.end };
          return locus.chrom === meta.chrom && meta.peaks.some(p => p.start < locus.end && p.end > locus.start);
        });
        const overlappingPan = requireStagedCommit
          ? (runViewsStillCurrent(runViews, postCommit, 'panOrZoom') && allPanelsOverlapPeaks)
          : runViewsStillCurrent(runViews, postCommit, 'loadedWindow');
        if (
          runId !== clusterRunRef.current
          || (!progressive.current() && exactView)
          || postCommit.activeClusterTreeNodeId !== startBranch
          || !noLocalAssignmentEdits
          || !cohortStillCompatible
          || !panelsStillCompatible
          || !(exactView || overlappingPan)
        ) {
          const rb = await rollbackCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
          if (!rb.resolved) {
            report('error', 'Clustering was cancelled locally, but server rollback could not be confirmed; refresh or cluster again to resync server state.');
            return;
          }
          report('error', 'View or clustering state changed while committing clustering, so its results were not applied. Cluster again here.');
          return;
        }
        if (!exactView || !progressive.current()) reconciledCommittedFit = true;
      }

      const applyClusterCommit = () => {
      seedHistoryBaseline(useBrowserStore.getState(), 'Before clustering', 'clustering');

      // Flatten backend results to stateKey -> { readId -> cluster }.
      const resultsByKey: Record<string, Record<string, number>> = {};
      const preparationSamples = { ...now.clusterPreparationSamples };
      useBrowserStore.setState(s => ({ panels: s.panels.map(p => clusterWindows.some(w => w.result_key === (p.stateKey ?? p.datasetId)) ? { ...p, liftGroupByHaplotype: false } : p) }));
      for (const [resultKey, result] of Object.entries(res.results)) {
        const keys=!sendExplicitDisplayWindows&&useExistingChromPath?clusterWindows.filter(view=>(view.chrom===chrom?view.dataset_id:`${view.dataset_id}_${view.chrom}`)===resultKey).map(view=>view.result_key):[resultKey];
        for (const key of keys.length ? keys : [resultKey]) {
          let panelAssignments = result.assignments || {};
          // Defensively intersect subcluster results with the exact parent scope (placement-aware
          // via matchesExactId so lifted record keys match cleanly; Round 34 M1 / Round 35 M1).
          if (subclusterRun) {
            const cw = clusterWindows.find(w => w.result_key === key);
            const parentIds = cw ? windowFullScope(cw) : undefined;
            if (parentIds && cw?.exact_read_ids) {
              const allowed = new Set(parentIds);
              panelAssignments = Object.fromEntries(
                Object.entries(panelAssignments).filter(([id]) => matchesExactId(allowed, id)),
              );
            }
          }
          // Independently enforce displayed-cohort intersection on displayed-only runs so
          // sibling/undisplayed reads cannot leak into panel assignments (Round 37 H7).
          if (displayedOnly && !isPreview) {
            const dispWin = previewWindows.find(view => view.result_key === key);
            if (dispWin?.read_ids) {
              const dispAllowed = new Set(dispWin.read_ids);
              panelAssignments = Object.fromEntries(
                Object.entries(panelAssignments).filter(([id]) => matchesExactId(dispAllowed, id)),
              );
            }
          }
          resultsByKey[key] = panelAssignments;
          const inherited = original.clusterPreparationSamples[key];
          if (isPreview || displayedOnly) {
            const view = previewWindows.find(view => view.result_key === key)!;
            preparationSamples[key] = { dataset_id: view.dataset_id, result_key: key,
              chrom: view.chrom, start: view.start, end: view.end,
              method: isPreview ? 'displayed_reads_v1' : 'displayed_only_v1',
              sample_seed: analysisSampleSeed, target_names: view.read_ids.length,
              selected_names: view.read_ids.length, total_alignments: view.read_ids.length,
              prepared_reads: view.read_ids.length, used: Object.keys(panelAssignments).length,
              fingerprint: `display:${runId}:${key}`,
              ...(!isPreview ? {
                fit_cohort_key: fitCohortKeysAtStart[view.dataset_id],
                fitted_read_ids: Object.keys(panelAssignments),
                filtered_at_fit: Boolean(original.filteredReadIds?.[key] || original.jupyterReadFilter?.[view.dataset_id]),
              } : {}) };
          } else if (result.preparation_sampling) preparationSamples[key] = result.preparation_sampling;
          else if (result.analysis_capped) {
            const view = clusterWindows.find(w => w.result_key === key);
            const usedCount = Object.keys(result.assignments || {}).length;
            const totalCov = result.peak_covering_read_count ?? result.eligible_read_count ?? (usedCount + 1);
            const selectedCount = result.analysis_read_count ?? usedCount;
            preparationSamples[key] = {
              dataset_id: view?.dataset_id ?? key,
              result_key: key,
              chrom: view?.chrom ?? chrom,
              start: view?.start ?? start,
              end: view?.end ?? end,
              method: 'analysis_read_cap_v1',
              sample_seed: analysisSampleSeed,
              target_names: analysisSampleCount ?? selectedCount,
              selected_names: selectedCount,
              total_alignments: Math.max(totalCov, selectedCount + 1),
              prepared_reads: selectedCount,
              used: usedCount,
              fingerprint: `cap:${runId}:${key}`,
            };
          } else if ((subclusterRun || hasExplicitFilter) && inherited && inherited.method !== 'displayed_reads_v1' && inherited.method !== 'displayed_only_v1') {
            preparationSamples[key] = { ...inherited, used: Object.keys(result.assignments || {}).length };
          }
          else delete preparationSamples[key];
        }
      }

      // Clustering a handful of reads into many clusters looks like a result
      // but isn't one; say so instead of silently producing 1-read clusters.
      const MIN_READS_PER_CLUSTER = 10;
      const needsK = clusterMethod === 'kmeans' || clusterMethod === 'minibatch';
      // Datasets are clustered together, so count the whole fitted population
      // (backend result keys, not duplicate panel aliases).
      const clusteredReads = Object.values(res.results)
        .reduce((total, result) => total + Object.keys(result.assignments ?? {}).length, 0);
      // What was clustered, where (the panels' names), then what was left out and any warning.
      const clusteredPanelConfigs = Object.entries(resultsByKey).filter(([, a]) => Object.keys(a).length > 0)
        .flatMap(([key]) => panels.filter(p => (p.stateKey ?? p.datasetId) === key && p.contentType === 'dataset'));
      const clusteredPanels = [...new Set(clusteredPanelConfigs.map(panel => panelTargetLabel(useBrowserStore.getState(), panel).short))];
      if (!isPreview) {
      report(clusteredReads > 0 ? 'done' : 'error', clusteredReads > 0
        ? `Clustered ${clusteredReads.toLocaleString()} read${clusteredReads === 1 ? '' : 's'}${clusteredPanels.length ? ` in ${clusteredPanels.join(', ')}` : ''} at ${basis.what}`
          + `${basis.unused ? ` (${basis.unused})` : ''}.`
        : `No reads covered ${basis.scope === 'whole-view' ? basis.what : 'the selected peaks'}, so nothing was clustered.`, clusteredPanelConfigs.map(p => p.id));
      if (res.joint_cohort && clusteredPanelConfigs.some(p => datasets.find(d => d.id === p.datasetId)?.data_type === 'bam_livelift')) {
        const joint = res.joint_cohort;
        report('note', `Joint cohort: ${joint.shared_molecules.toLocaleString()} shared molecules (provenance group + read name); ${joint.policy === 'by_molecule' ? `${joint.removed_rows} duplicate rows removed` : 'native and lifted copies kept'}.`);
        for (const [key, result] of Object.entries(res.results)) if (result.cohort) {
          const c = result.cohort;
          report('note', `${key}: ${Object.keys(result.assignments ?? {}).length} clustered cohort rows; ${c.folded ? 'folding enabled' : 'one row per record/orientation/placement'}. Loaded cohort: ${c.records} records, ${c.supplementary_rows} supplementary rows, ${c.alternative_rows} alternative rows, ${c.excluded_alt} alternatives excluded.`);
        }
      }
      for (const note of scopeNotes) report('note', note);
      const performanceNote = performanceSamplingNote(res.results);
      if (performanceNote) report('note', performanceNote);
      if (needsK && clusteredReads > 0 && clusteredReads < clusterK * MIN_READS_PER_CLUSTER) {
        report('note',
          `Only ${clusteredReads} read${clusteredReads === 1 ? '' : 's'} were clustered into up to ${clusterK} clusters, so the clusters may not be meaningful. `
          + 'Zoom out, turn off "Full-length", or use fewer clusters.',
        );
      }

      }
      if (subclusterRun && !previewApplied) {
        // Ensure a parent node exists to branch from (e.g. clusters loaded from a
        // session before any tree was captured). commitSubcluster then folds
        // non-subset reads into the hidden -1 bucket and leaves the parent intact.
        if (!useBrowserStore.getState().activeClusterTreeNodeId) {
          useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'All reads' });
        }
        const clusterLabel = sourceClusterIds.length > 0
          ? sourceClusterIds.map(cluster => cluster === UNASSIGNED_CLUSTER_ID ? 'Unassigned' : `C${cluster}`).join('+')
          : 'focused';
        useBrowserStore.setState({ clusterPreparationSamples: preparationSamples });
        useBrowserStore.getState().commitSubcluster(resultsByKey, {
          sourceClusterIds,
          sourceLabel: `from ${clusterLabel}`,
          name: `Subcluster ${clusterLabel}`,
          readScope: branchReadScopeForStateKeys(readIdsMap, keyMap),
          labelSpace: runLabelSpace,
        });
      } else {
        useBrowserStore.setState({ clusterPreparationSamples: preparationSamples });
        // A k-means refit keeps its canonical numbers: what was set on the preview's clusters follows them.
        if (!matchedSpace && !isPreview && previewAssignments && CANONICAL_CLUSTER_METHODS.has(clusterMethod)) {
          useBrowserStore.setState(carryPreviewClusterState(useBrowserStore.getState(), Object.keys(resultsByKey),
            previewAssignments, resultsByKey));
        }
        for (const [sk, assigns] of Object.entries(resultsByKey)) {
          const completed = subclusterRun && previewApplied
            ? { ...Object.fromEntries(Object.keys(now.clusterAssignments[sk] ?? {}).map(id => [id, UNASSIGNED_CLUSTER_ID])), ...assigns }
            : assigns;
          useBrowserStore.getState().setClusterAssignments(sk, completed, { labelSpace: runLabelSpace, preservePreparation: true });
          if (subclusterRun && previewApplied) useBrowserStore.setState(current => ({
            clusterFocus: { ...current.clusterFocus, [sk]: new Set(Object.values(assigns).filter(id => id !== UNASSIGNED_CLUSTER_ID)) },
          }));
        }
        useBrowserStore.setState({ clusterPreparationSamples: preparationSamples });
      }

      // Dynamic-clustering definition mirrors onto the now-active node (the new
      // child for a subcluster run, or the root for a full run). Combinatorial
      // uses binary patterns; other methods (kmeans, etc.) use per-cluster
      // centroids. Either enables dynamic reassignment as the viewport changes.
      // (Matched: the reference's centroids stay the model, the clusters this fit added join it.)
      const model = matchedSpace && runReference ? { ...res, cluster_centroids: modelAfterMatch(runReference.centroids, res.cluster_centroids) } : res;
      if (adoptClusterFit(model, clusterMethod, runPeakRegions, runLabelSpace, runSignature,
        matchedSpace ? clusterWindows.map(view => view.result_key) : undefined)) {
        fitViewportCohortKeysRef.current = { ...fitCohortKeysAtStart };
        fitViewportWindowKeysRef.current = new Set(clusterWindows.map(view => view.result_key));
        const latestState = useBrowserStore.getState();
        const latestExcluded = useReadActionsStore.getState().excludedReadIds;
        fitViewportWindowDigestsRef.current = Object.fromEntries(
          eligibleDynamicWindowsFor(latestState, latestExcluded).map(w => [
            w.result_key,
            `${w.chrom}:${w.start}-${w.end}#${scopeDigestOf({ read_ids: w.read_ids, exact_read_ids: w.exact_read_ids, exclude_read_ids: w.exclude_read_ids, filter_groups: w.filter_groups })}`,
          ]),
        );
        const latestPins = useReadActionsStore.getState().pinnedReadIds;
        const latestTargetIds = getTargetDatasetIds(latestState.selectedDatasets, latestState.panels, latestState.datasets);
        const latestWindowKeys = dynamicWindowDigestFor(latestState, latestExcluded);
        const latestFitDigest = JSON.stringify(latestTargetIds.map(id => [id, dynamicFitCohortKey(latestState, id, latestPins)]));
        const latestRefillOwned = latestState.panels
          .filter(p => p.contentType === 'dataset' && Boolean(p.stateKey ?? p.datasetId))
          .map(p => (p.stateKey ?? p.datasetId)!)
          .filter(k => refillRequestKey(latestState, k, latestExcluded) != null)
          .sort()
          .join(',');
        const latestDisplaySampling = latestState.panels
          .filter(p => p.contentType === 'dataset' && Boolean(p.stateKey ?? p.datasetId))
          .map(p => {
            const k = (p.stateKey ?? p.datasetId)!;
            const st = latestState.readTrackStatus?.[k];
            if (!st || st.loading || st.stale || st.fetchFailed || st.zoomedOut || st.chrom !== chrom || st.start !== start || st.end !== end) {
              return `${k}:pending`;
            }
            return `${k}:${st.samplingLevel === 0 ? 'full' : (st.samplingLevel ?? 'unknown')}`;
          })
          .sort()
          .join(',');
        const latestModelObj = Object.keys(latestState.clusterPatterns ?? {}).length > 0
          ? latestState.clusterPatterns
          : latestState.clusterCentroids;
        const latestModelKey = `${latestState.clusterModelLabelSpace ?? ''}|${latestState.clusterModelSignature ?? ''}|${fitIdentity(latestModelObj)}`;
        const pannedSinceFit = latestState.chrom !== chrom || latestState.start !== start || latestState.end !== end;
        if (pannedSinceFit) {
          useBrowserStore.setState({ restoredClusterViewport: null } as any);
          lastDynamicClusterRef.current = null;
        } else {
          lastDynamicClusterRef.current = {
            chrom,
            start,
            end,
            cohortKey: JSON.stringify([latestFitDigest, latestWindowKeys, latestRefillOwned, latestDisplaySampling, latestState.analysisSampleSeed || '', latestModelKey]),
          };
        }
      }

      // With each window's view (locus and reference), so its charts use them only there.
      useBrowserStore.getState().setClusterWindowPeaks(windowPeaks ? {
        ...(basis.scope ? { scope: basis.scope } : {}),
        regions: runPeakRegions,
        byKey: windowPeaks,
        views: Object.fromEntries(clusterWindows.map(view => [view.result_key, { chrom: view.chrom, start: view.start, end: view.end, genome: runGenome ?? null }])),
      } : null);

      // Global dynamic assignment has one chromosome/coordinate scope and no
      // strand. Keep independent-window and one-strand results frozen until an
      // explicit rerun.
      if(basis.scope === 'whole-view'||panels.some(panel=>(panel.viewportOverride||panel.strand||panel.readSubset)&&panel.datasetId&&datasetIds.includes(panel.datasetId))){
        useBrowserStore.getState().setDynamicClustering(false);
      }

      // A preview remains fixed while the original full scope is refined (displayed-only fits keep dynamic panning ON).
      if (Object.keys(resultsByKey).some(key => preparationSamples[key] && preparationSamples[key].method !== 'displayed_only_v1')) {
        useBrowserStore.getState().setDynamicClustering(false);
      }

      // A full (non-subcluster) run must persist its result into the root node;
      // subcluster runs already created their node atomically above.
      if (!subclusterRun || previewApplied) {
        const afterClusterState = useBrowserStore.getState();
        const fitViewport = { chrom, start, end };
        if (afterClusterState.activeClusterTreeNodeId) {
          afterClusterState.syncActiveClusterTreeNode({ viewport: fitViewport });
        } else {
          afterClusterState.captureActiveClusterTreeNode({ name: 'All reads', viewport: fitViewport });
        }
      }

      for (const [resultKey, result] of Object.entries(res.results)) {
        if (!result.record_sources) continue;
        const keys = !sendExplicitDisplayWindows && useExistingChromPath ? clusterWindows.filter(view =>
          (view.chrom === chrom ? view.dataset_id : `${view.dataset_id}_${view.chrom}`) === resultKey).map(view => view.result_key) : [resultKey];
        for (const key of keys.length ? keys : [resultKey]) {
          const dsid = clusterWindows.find(w => w.result_key === key)?.dataset_id;
          if (dsid) adoptLinearSources(key, dsid, result.record_sources, subclusterRun);
        }
      }

      if (DEBUG) console.log('Unified clustering complete:', Object.fromEntries(
        Object.entries(res.results).map(([k, v]) => [k, v.cluster_counts])
      ));

      useBrowserStore.getState().pushSnapshot(`${isPreview ? 'Preview: ' : ''}${clusterRunLabel(clusterMethod, clusterK, original.clusterResolution)}`);
      };
      if (reconciledCommittedFit) {
        progressive.commitReconciled(applyClusterCommit);
        lastDynamicClusterRef.current = null;
      } else if (!progressive.commit(applyClusterCommit)) {
        if (fitted.staged_fit_id) {
          const rb = await rollbackCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
          if (!rb.resolved) {
            report('error', 'Clustering was cancelled locally, but server rollback could not be confirmed; refresh or cluster again to resync server state.');
          }
        }
        return;
      }
      if (fitted.staged_fit_id) {
        void finalizeCommittedStagedFits(requestLocus.chrom, requestLocus.start, requestLocus.end, [fitted.staged_fit_id]);
      }
      const afterPhase = useBrowserStore.getState();
      startBranch = afterPhase.activeClusterTreeNodeId;
      if (isPreview) {
        previewAssignments = Object.fromEntries(Object.entries(res.results).map(([k, r]) => [k, r.assignments ?? {}]));
        previewApplied = true;
        expectedBaseline = afterPhase;
        expectedSources = Object.fromEntries(
          clusterWindows.map(v => [v.result_key, afterPhase.clusterAssignments[v.result_key]]),
        );
        expectedModelSig = afterPhase.clusterModelSignature;
        const afterPreviewExcluded = useReadActionsStore.getState().excludedReadIds;
        expectedScopeDigests = Object.fromEntries(
          initialPanelMeta.map(meta => [meta.resultKey, scopeDigestOf(panelDisplayScope(afterPhase, afterPreviewExcluded, meta.resultKey))]),
        );
        setClustering(false);
        progressive.refine();
        // Give the preview a paint before starting the full request.
        await new Promise(resolve => setTimeout(resolve, 100));
      } else progressive.complete();
      }
    } catch (err) {
      if (progressive.signal.aborted) return;
      progressive.cancel();
      console.error('Clustering failed:', err);
      if (runId === clusterRunRef.current) report('error', err instanceof Error ? err.message : String(err));
    } finally {
      progressive.dispose();
      if (runId === clusterRunRef.current) { setClusteringBusy(false); setClustering(false); }
    }
    } finally {
      if (clusterGuard.protectionToken) {
        void releaseProtectionToken(clusterGuard.protectionToken, clusterGuard.projectId);
      }
    }
  }, [chrom, start, end, dynamicCohortKey, datasets, selectedDatasets, panels, getSelectedPeakRegions, clusterK, clusterMethod, subnucleosomalThreshold, accessibilityThreshold, spanningOnly, analysisSampleCount, analysisSampleSeed, clusterFeatureRules]);

  // Run-cluster bridge: the Copilot apply_cluster_rule action switches the
  // cluster mode then fires fiberhmm:run-cluster to actually run clustering —
  // the same thing clicking "Cluster Reads" (handleCluster) does. The listener
  // was lost in the v2.11 cluster refactor, leaving apply_cluster_rule a no-op;
  // re-wire it here, next to the rescan-rule handler, via a ref to dodge stale
  // closures over handleCluster.
  const handleClusterRef = useRef(handleCluster);
  useEffect(() => { handleClusterRef.current = handleCluster; }, [handleCluster]);
  useEffect(() => {
    const handler = () => { void handleClusterRef.current(); };
    window.addEventListener('fiberhmm:run-cluster', handler);
    registerClusterRunner((opts) => handleClusterRef.current(opts));
    return () => {
      window.removeEventListener('fiberhmm:run-cluster', handler);
      registerClusterRunner(null);
    };
  }, []);

  const [sorting, setSorting] = useState(false);

  // Each sort takes a number; a newer sort supersedes a pending one.
  // Unified sort handler
  // The Sort request that last turned the busy flag on (a sort that waited for a refill pass clears it only if no
  // newer Sort has taken it since).
  const sortingOwner = useRef(0);
  const handleSort = useCallback(async (
    sortBy: string,
    rule?: import('../types').ColorRule,
    analysisSortRule?: AnalysisSortRule,
    options?: { preserveClusterOrder?: boolean; warm?: AbortSignal },
  ) => {
    // A warm-up (3.1.5, after a refill pass lands): the very requests this sort would send, answered by the server as
    // a background cache fill. It takes no sort turn, run or progress, shows nothing and applies nothing.
    const warm = options?.warm;
    const request = warm ? 0 : nextSortRequest();
    const sortRun = warm ? 0 : beginRun('sort');
    const reportSort = (tone: 'error' | 'note' | 'done', text: string) => {
      if (!warm) setRunResult('sort', { tone, text, alwaysShow: tone === 'note' }, sortRun);
    };
    const branch = useBrowserStore.getState().activeClusterTreeNodeId ?? null;
    // A late answer for another branch or sort doesn't apply; a view whose
    // panels moved meanwhile (checked per view below) neither.
    const superseded = () => {
      if (warm) return warm.aborted;
      if (!isCurrentSortRequest(request)) return true;
      if ((useBrowserStore.getState().activeClusterTreeNodeId ?? null) !== branch) {
        reportSort('error', 'The cluster branch changed while sorting. Sort again on the current branch.');
        return true;
      }
      return false;
    };

    // Only shown read panels are targets; a split's collapsed source stays untouched. A member folded into a shown
    // graph counts as shown (its sub-band is in the host's graph; the band orders its rows by this sort).
    const targetPanels = panels.filter(p => !p.collapsed || foldedInShownGraph(p, panels));
    const keyMap = getStateKeyMap(selectedDatasets, targetPanels, []);
    const datasetIds = Object.keys(keyMap);
    // Each target panel is sorted at its own locus and reference.
    const stateKeyToDs: Record<string, string> = {};
    for (const dsId of datasetIds) for (const sk of (keyMap[dsId]?.length ? keyMap[dsId] : [dsId])) stateKeyToDs[sk] = dsId;
    // Clusters just hidden: their refill pass relabels the panel's working set. Sort the labels it will show, not the
    // fit's alone (a sort sent before the pass lands is discarded by it, or leaves the reads it adds unsorted).
    if (refillPendingKeys(useBrowserStore.getState(), Object.keys(stateKeyToDs),
      useReadActionsStore.getState().excludedReadIds as HiddenReads).length) {
      if (warm) return;   // (warmed once the pass lands)
      const asked = useBrowserStore.getState();
      const runAsked = activeProgressiveRun();
      sortingOwner.current = request;
      setSorting(true);
      const waited = await waitForRefill(Object.keys(stateKeyToDs), () => !isCurrentSortRequest(request));
      // (Busy again below once the sort itself starts.)
      if (sortingOwner.current === request) setSorting(false);
      if (waited === 'stopped') return;
      if (waited === 'timeout' || waited === 'failed') {
        reportSort('error', waited === 'failed'
          ? 'Fill from all reads failed for the hidden clusters, so nothing was sorted. Show the clusters again or turn Fill from all reads off, then sort.'
          : 'Fill from all reads has not finished for the hidden clusters, so nothing was sorted. Sort again once it has.');
        return;
      }
      // What this sort was asked with (the view, filters, selections, undo position) still holds, and no other
      // analysis started meanwhile (starting this one would stop it).
      const changed = sortWaitInvalidated(asked, useBrowserStore.getState(), Object.keys(stateKeyToDs))
        ?? (activeProgressiveRun() && activeProgressiveRun() !== runAsked
          ? 'Another analysis started while the hidden clusters were filling, so nothing was sorted. Sort again.' : null);
      if (changed) { reportSort('error', changed); return; }
    }
    const groups = sortViewGroups({
      stateKeys: Object.keys(stateKeyToDs),
      stateKeyToDs,
      panels: targetPanels,
      main: { chrom, start, end },
      rule: analysisSortRule,
      allPeaks: useBrowserStore.getState().getAllPeaks(),
      selectedPeaks,
      peakModes,
      selectedGenes,
    });
    if (groups.length === 0) {
      reportSort('error', 'Choose a read panel to sort.');
      return;
    }

    // Parse layer-aware sort encoding: "occupancy@<layer>".
    // Plain values (similarity, rule, etc.) pass through unchanged.
    let backendSortBy = sortBy;
    let sortLayer: string | undefined;
    let sortRulePayload: RuleTermPayload | undefined;
    let sortDescending = true;
    let sortTranscriptionState: TranscriptionStateRuleKind | null = null;
    let sortGeneIds: string[] | undefined;
    let sortMoleculeMetric: string | undefined;
    let sortFeatureHub: FeatureHubRequest | undefined;
    if (analysisSortRule) {
      const term = analysisSortRule.terms[0];
      const problem = analysisRuleTermProblem(term);
      if (problem) {
        reportSort('error', `Sort rule "${analysisSortRule.name}" ${problem}.`);
        return;
      }
      sortTranscriptionState = transcriptionStateFromTerm(term);
      sortGeneIds = sortTranscriptionState ? geneIdsForAnalysisRule(analysisSortRule) : undefined;
      if (sortTranscriptionState && (!sortGeneIds || sortGeneIds.length === 0)) {
        reportSort('error', `Sort rule "${analysisSortRule.name}" needs a selected gene.`);
        return;
      }
      if (groups.every(group => group.windows.length === 0)) {
        reportSort('error', `Sort rule "${analysisSortRule.name}" has no regions in scope.`);
        return;
      }
      sortLayer = layerFromSortTerm(term) ?? undefined;
      sortDescending = analysisSortRule.descending;
      // Molecule metric and hub hit terms read no layer.
      const layerFree = sortRuleRequestFields(analysisSortRule);
      if (sortTranscriptionState) {
        backendSortBy = 'transcription_state';
        sortLayer = undefined;
        sortRulePayload = undefined;
      } else if (layerFree) {
        backendSortBy = layerFree.sortBy;
        sortLayer = undefined;
        sortRulePayload = undefined;
        if (layerFree.sortBy === 'value') sortMoleculeMetric = layerFree.moleculeMetric;
        else sortFeatureHub = layerFree.featureHub;
      } else if (analysisSortRule.metric === 'count' || analysisSortRule.metric === 'value') {
        // ('value' belongs to molecule metrics: a layer term saved with it counts.)
        backendSortBy = 'rule';
        sortRulePayload = rulePayloadFromSortTerm(term);
      } else {
        backendSortBy = analysisSortRule.metric === 'rate'
          ? 'fp_rate'
          : analysisSortRule.metric;
      }
    }
    if (sortBy.includes('@')) {
      const atIdx = sortBy.indexOf('@');
      backendSortBy = sortBy.slice(0, atIdx);
      const clusteringMode = sortBy.slice(atIdx + 1);
      // Map clustering mode IDs → actual layer names the backend recognizes.
      // 'accessibility' isn't a layer — resolve to msp when present, else let
      // the backend fall through to primary intervals by passing undefined.
      if (clusteringMode === 'accessibility') {
        sortLayer = datasets.some(d => d.available_layers?.msp) ? 'msp' : undefined;
        if (!sortLayer) backendSortBy = 'accessibility';
      } else {
        sortLayer = clusteringMode;
      }
    }

    const initial = useBrowserStore.getState();
    let expected = initial;
    const changedPanels = new Set<string>();
    const progressive = warm ? warmRun(warm) : beginProgressiveAnalysis('sort', Object.keys(stateKeyToDs));
    // Similarity/projection order cluster centroids or a shared map, whose
    // definition must use the complete fitted cohort.
    const preview = !['similarity', 'projection'].includes(backendSortBy)
      && Object.keys(stateKeyToDs).some(key => initial.activeReadIds[key]?.length);
    // Where each view's panels are when Sort is asked (before any request, preview or full): checked again just
    // before each round's orders are applied, so a panel moved during the preview gets neither.
    const sentViews = groups.map(group => captureRunViews(initial, Object.values(group.stateKeysByDataset).flat()));
    if (!warm) {
      sortingOwner.current = request;
      setSorting(true);
    }
    try {
      for (const isPreview of preview ? [true, false] : [false]) {
      if (!progressive.current()) return;
      const results: Array<{
        stateKey: string; scoped: boolean;
        result: { cluster_order?: number[]; read_sort_order?: string[]; no_op_reason?: string; cluster_stats?: Record<string, { sum: number; n: number }> };
      }> = [];
      const panelReadIds = Object.fromEntries(sharedClusterWindows({ ...initial, selectedDatasets: new Set() }, datasetIds)
        .filter(w => w.read_ids !== undefined).map(w => [w.result_key, w.read_ids!]));
      const resultViews: number[] = [];
      let responseError = false;
      for (const [groupIndex, group] of groups.entries()) {
        // A rule with no region in this view: nothing to sort here.
        if (analysisSortRule && group.windows.length === 0) continue;
        // FirePeak start/end are absolute genomic coordinates; the backend compares against absolute read midpoints.
        const groupPeakRegions = group.peaks.map(p => [p.start, p.end]);
        const scopeWindows = analysisSortRule ? group.windows : selectedPeakWindowsForSort(group.peaks, selectedPeaks);
        for (const round of sortRounds(group.datasetIds, group.stateKeysByDataset)) {
          const roundIds = Object.keys(round);
          const sortState = initial;
          const sentAssignments = Object.fromEntries(roundIds.map(id => [id, sortState.clusterAssignments[round[id]]]));
          const { readIds: sortReadIds, clusterAssignments: sortClusterAssignments } = resolveSortRequestScope({
            datasetIds: roundIds,
            sortKeyMap: Object.fromEntries(roundIds.map(id => [id, [round[id]]])),
            clusterAssignments: sortState.clusterAssignments,
            selectedClusters: sortState.selectedClusters,
            clusterFocus: sortState.clusterFocus,
            filteredReadIds: sortState.filteredReadIds,
            activeClusterTreeNodeId: sortState.activeClusterTreeNodeId,
            clusterTreeNodes: sortState.clusterTreeNodes,
            panelReadIds,
          });
          // Only the reads each panel shows: its notebook read filter, without the reads hidden in it (Hide read; the
          // server drops those from an unscoped panel too).
          const hiddenByPanel = useReadActionsStore.getState().excludedReadIds;
          const excludeReadIds: Record<string, string[]> = {};
          for (const id of roundIds) {
            const hidden = hiddenByPanel[round[id]];
            const narrowed = displayedSortScope(sortReadIds[id], sortState.jupyterReadFilter[id], hidden);
            if (narrowed !== undefined) sortReadIds[id] = narrowed;
            if (hidden?.size) excludeReadIds[id] = [...hidden].sort();
          }
          if (isPreview) {
            const full = { ...sortReadIds };
            for (const id of roundIds) sortReadIds[id] = displayedScope(initial.activeReadIds[round[id]], sortReadIds[id], initial.activeReadKeys?.[round[id]]);
            // The display already holds the round's whole scope (e.g. a split panel's frozen reads): only the full
            // request, not the same reads sorted twice.
            if (roundIds.every(id => full[id] !== undefined && new Set(full[id]).size === sortReadIds[id].length)) continue;
          }
          // A split lifted panel sorts its own haplotype's rows (one state key per dataset in a round).
          const liftHapByDataset = liftHapsForRound(round, targetPanels);
          const projectionMap = backendSortBy === 'projection'
            ? projectionMapAssignments(sortState, hiddenByPanel, round, sentAssignments) : {};
          const res = await sortReads(group.chrom, group.start, group.end, spanningOnly, roundIds, backendSortBy, {
            ...(Object.keys(liftHapByDataset).length ? { liftHapByDataset } : {}),
            rule: sortRulePayload ?? (rule ? {
              size_min: rule.sizeMin, size_max: rule.sizeMax, conditions: rule.conditions,
              quality_gates: qualityGatesPayload(rule.qualityGates),
              ...nucConditionsPayload(rule),
            } : undefined),
            descending: sortDescending,
            moleculeMetric: sortMoleculeMetric,
            featureHub: sortFeatureHub,
            // One cluster order for every panel of a fit (the shared cluster order): the datasets of a request pool their
            // clusters when one fit labelled them, whatever the panels' navigation links (panels fitted separately are
            // never pooled by number). Per-panel order: each panel sorts on its own (navigation links don't pool it).
            linked: sortState.clusterOrderScope !== 'per-panel'
              && oneLabelSpace(roundIds.map(id => round[id]), key => labelSpaceOf(sortState, key),
                key => Object.keys(sortState.clusterAssignments[key] ?? {}).length > 0),
            // (Similarity after a graph run: the run's regions, which the datasets do not hold; graph features review.)
            peakRegions: backendSortBy === 'similarity' && !sortState.clusterPeakRegions.length && sortState.clusterMatchedRun?.graph?.regions?.length
              ? sortState.clusterMatchedRun.graph.regions.map(r => [r.start, r.end])
              : groupPeakRegions.length > 0 ? groupPeakRegions : undefined,
            selectedPeakWindows: scopeWindows,
            layer: sortLayer,
            transcriptionState: sortTranscriptionState,
            geneIds: sortGeneIds,
            readIds: Object.keys(sortReadIds).length > 0 ? sortReadIds : undefined,
            ...(Object.keys(excludeReadIds).length ? { excludeReadIds } : {}),
            clusterAssignments: Object.keys(sortClusterAssignments).length > 0 ? sortClusterAssignments : undefined,
            sampleSeed: analysisSampleSeed,
            signal: progressive.signal,
            // The Projection tab's map: the clustering's peaks (this view's own
            // matched peaks for a run over several loci), rules and threshold.
            projection: backendSortBy === 'projection' ? {
              // (A graph run keeps its regions in the run, not in clusterPeakRegions; graph features review.)
              peakRegions: clusterChartRunPeaks((sortState.clusterPeakRegions.length ? sortState.clusterPeakRegions
                : (sortState.clusterMatchedRun?.graph?.regions ?? [])).map(p => ({ ...p, mode: p.mode ?? 'accessibility' })), sortState.clusterWindowPeaks, roundIds.map(id => round[id]),
                { chrom: group.chrom, start: group.start, end: group.end, genome: group.genome ?? null }, chrom)
                .map(p => ({ start: p.start, end: p.end, mode: p.mode || 'accessibility' })),
              clusterFeatureRules: sortState.clusterFeatureRules,
              subnucleosomalThreshold: sortState.subnucleosomalThreshold,
              // The map is of every clustered read (as the Projection tab draws it),
              // even when only selected or focused clusters are sorted.
              // The reads each panel shows, never narrowed to the selected clusters (Codex round 3 #12).
              clusterAssignments: projectionMap,
              // Under cluster refill: laid out from the fit's members, the refilled reads placed on it (3.1.5).
              mapReadIds: projectionMapReadIds(sortState.clusterRefillInfo, round, sentAssignments, projectionMap),
              // Metric columns rank against the fit's cohort, as the Projection tab's map does.
              metricCohort: sortState.clusterMetricCohort,
            } : undefined,
            // A panel on another assembly: its reference (chromosomes, genes).
            panelGenome: group.genome ?? null,
            ...(warm ? { warm: true } : {}),
          });
          if (superseded() || !progressive.current()) return;
          if (warm) continue;
          if (res.error) { responseError = true; reportSort('error', res.error); continue; }
          for (const [dsId, result] of Object.entries(res.results)) {
            if (round[dsId]) {
              results.push({ stateKey: round[dsId], scoped: sortReadIds[dsId] !== undefined, result });
              resultViews.push(groupIndex);
            }
          }
        }
      }

      if (superseded() || !progressive.current()) return;
      if (warm) continue;
      // No preview request was needed: straight to the full sort.
      if (isPreview && results.length === 0 && !responseError) continue;
      // Only the orders for panels still showing the view they were asked for
      // (a panel moved meanwhile, even while another view was being sorted,
      // keeps its order) and still for the clusters they were computed on
      // (reclustered, merged or restored meanwhile: they are for other clusters).
      const nowState = useBrowserStore.getState();
      const shown = sentViews.map(views => runViewsStillCurrent(views, nowState));
      const movedViews = shown.filter(ok => !ok).length;
      const applicable = results.filter(({ stateKey }, i) => runViewsStillCurrent(sentViews[resultViews[i]].filter(view => view.stateKey === stateKey), nowState)
        && sortStateStillCurrent(expected, nowState, stateKey));
      if (applicable.length < results.length) {
        reportSort(applicable.length ? 'note' : 'error', movedViews > 0
          ? 'The sort finished after the panels it was for moved, so it was not applied there. Sort again here.'
          : 'The clusters, filters or read order changed while sorting, so it was not applied there. Sort again.');
      }
      if (applicable.length === 0) {
        if (results.length === 0 && !responseError) reportSort('error', 'No reads to sort in the target panels. Check the region and filters.');
        return;
      }
      // The shared cluster order: one order pooled over every request of this sort (split panels and panels at other
      // loci are requests of their own), applied to every panel.
      // (A panel whose own values all tie is a no-op on its own, but its clusters' values still count in the pool.)
      const sharedSorted = nowState.clusterOrderScope !== 'per-panel'
        ? pooledClusterOrders(applicable, sortDescending, key => labelSpaceOf(nowState, key))
        : null;
      const finalFor = sharedSortOrders(nowState, applicable);
      // Every targeted panel's sorted order, a panel already in it too (Codex round 4 #1): written together, so an
      // untargeted panel's old order never outranks a targeted one's in the harmonisation.
      const targetOrders: Record<string, number[]> = {};
      const updates = applicable.flatMap(({ stateKey: sk, scoped, result }) => {
        // A panel whose own values all tie still takes the pooled order when the pool's clusters differ (as one linked
        // request does): the answer must not depend on how the panels were split into requests.
        const pooledHere = sharedSorted?.get(labelSpaceOf(nowState, sk) ?? `own:${sk}`);
        if (result.no_op_reason && !(pooledHere && pooledOrderInformative(applicable
          .filter(a => (labelSpaceOf(nowState, a.stateKey) ?? `own:${a.stateKey}`) === (labelSpaceOf(nowState, sk) ?? `own:${sk}`))
          .map(a => a.result)) && result.cluster_order?.length)) {
          if (!isPreview) reportSort('note', result.no_op_reason);
          return [];
        }
        if (!result.read_sort_order?.length && !result.cluster_order?.length) {
          if (!isPreview) reportSort('error', 'No reads to sort in the target panels. Check the region and filters.');
          return [];
        }
        const oldClusters = nowState.clusterOrder[sk] ?? [];
        const pooled = sharedSorted?.get(labelSpaceOf(nowState, sk) ?? `own:${sk}`);
        const order = options?.preserveClusterOrder || !result.cluster_order?.length ? oldClusters
          : pooled ? finalFor(sk, pooled, scoped).filter(c => scoped || result.cluster_order!.includes(c))
          : mergeScopedSortOrder(oldClusters, result.cluster_order, scoped);
        const oldReads = nowState.readSortOrder[sk] ?? [];
        // Similarity only orders clusters; keep the order within each cluster.
        const reads = result.read_sort_order?.length
          ? mergeScopedReadOrder(oldReads, result.read_sort_order, scoped) : oldReads;
        const same = <T,>(a: T[], b: T[]) => a.length === b.length && a.every((v, i) => v === b[i]);
        if (order.length) targetOrders[sk] = order;
        if (same(order, oldClusters) && same(reads, oldReads) && !drawsNotebookOrder(nowState, sk)) return [];
        return [{ sk, order, reads }];
      });
      if (updates.length === 0 && !isPreview) {
        progressive.complete();
        if (changedPanels.size) {
          reportSort('done', `Sorted the full active subset in ${changedPanels.size} panel${changedPanels.size === 1 ? '' : 's'}.`);
          return;
        }
        if (applicable.every(({ result }) => !result.no_op_reason && (result.cluster_order?.length || result.read_sort_order?.length))) {
          reportSort('note', options?.preserveClusterOrder && backendSortBy === 'similarity'
            ? 'Cluster order is locked. Unlock it to sort by similarity.' : 'Reads are already in this order.');
        }
        return;
      }
      if (!isPreview && updates.every(({ sk, order, reads }) => (nowState.activeReadIds[sk]?.length ?? 0) > 1
        && !sortMovesVisibleReads(nowState.activeReadIds[sk], reads, order, nowState.clusterAssignments[sk] ?? {}))) {
        reportSort('note', 'The displayed reads are already in this order.');
      }
      if (!progressive.commit(() => {
      if (updates.length) {
      seedHistoryBaseline(useBrowserStore.getState(), 'Before sorting', 'sorting');
      // Every panel's order in one update: harmonised once (one at a time, an early panel is harmonised against
      // panels not yet written, which can undo the pooled order).
      useBrowserStore.getState().setClusterOrders({ ...targetOrders, ...Object.fromEntries(updates.map(({ sk, order }) => [sk, order])) });
      for (const { sk, reads } of updates) {
        changedPanels.add(sk);
        useBrowserStore.getState().setReadSortOrder(sk, reads);
        // An explicit toolbar sort takes over from an imported read order.
        useBrowserStore.setState(s => ({ jupyterReadOrder: { ...s.jupyterReadOrder, [sk]: [] } }));
      }

      if (!isPreview) reportSort('done', `Sorted the full active subset in ${changedPanels.size} panel${changedPanels.size === 1 ? '' : 's'}.`);
      // The Sort selector shows this choice again after Undo or a reopened session.
      useBrowserStore.setState({ sortSelection: rule ? `rule:${rule.id}` : sortBy });
      useBrowserStore.getState().pushSnapshot(`${isPreview ? 'Preview: ' : ''}Sort by ${analysisSortRule?.name || sortBy}`);
      }
      })) return;
      expected = useBrowserStore.getState();
      if (isPreview) {
        setSorting(false);
        progressive.refine();
        await new Promise(resolve => setTimeout(resolve, 100));
      } else progressive.complete();
      }
    } catch (err) {
      if (warm || !isCurrentSortRequest(request) || progressive.signal.aborted) return;
      progressive.cancel();
      console.error('Sort failed:', err);
      reportSort('error', `Sort failed: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      progressive.dispose();
      // (Its own busy flag: a Copilot sort supersedes this one without taking it.)
      if (!warm && sortingOwner.current === request) setSorting(false);
    }
  }, [chrom, start, end, datasets, selectedDatasets, panels, spanningOnly,
      selectedPeaks, peakModes, selectedGenes, analysisSampleSeed, layerFromSortTerm, rulePayloadFromSortTerm,
      transcriptionStateFromTerm, geneIdsForAnalysisRule]);

  // The first sort after a refill pass, warmed (3.1.5; features/clusterRefill/sortWarm.ts): once per landed pass, the
  // chosen sort's and the projection's requests as background warm-ups. A newer pass, the clusters shown again or
  // leaving the browser stops it; the server runs it behind every read load and analysis (a Sort clicked meanwhile).
  const handleSortRef = useRef(handleSort);
  handleSortRef.current = handleSort;
  useEffect(() => watchRefillLandings((sortBy, signal) =>
    handleSortRef.current(sortBy, undefined, undefined, { warm: signal })), []);

  const handleFilter = useCallback(async (analysisFilterRule: AnalysisFilterRule) => {
    if (datasets.length === 0) return;
    const request = nextFilterRequest();
    const filterRun = beginRun('filter');
    const reportFilter = (tone: 'error' | 'note' | 'done', text: string, panelIds?: string[]) =>
      setRunResult('filter', { tone, text, ...(panelIds?.length ? { panelIds } : {}) }, filterRun);

    const datasetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
    if (datasetIds.length === 0) return;

    // Each target panel is filtered at the region it shows: panels at their own
    // locus get their own request, with the rule's scope resolved there.
    const keyMap = getStateKeyMap(selectedDatasets, panels, datasets);
    const stateKeyToDs: Record<string, string> = {};
    for (const dsId of datasetIds) for (const sk of (keyMap[dsId] ?? [dsId])) stateKeyToDs[sk] = dsId;
    const main = { chrom, start, end };
    const groups = filterRegionGroups({
      stateKeys: Object.keys(stateKeyToDs),
      stateKeyToDs,
      panels,
      main,
      rule: analysisFilterRule,
      // FirePeak start/end are absolute genomic coordinates; the backend compares against absolute read midpoints.
      allPeaks: useBrowserStore.getState().getAllPeaks(),
      selectedPeaks,
      peakModes,
      selectedGenes,
    }).filter(group => group.windows.length > 0);
    if (groups.length === 0) {
      reportFilter('error', `Filter rule "${analysisFilterRule.name}" has no regions in scope.`);
      return;
    }

    const term = analysisFilterRule.terms[0];
    const problem = analysisRuleTermProblem(term);
    if (problem) {
      reportFilter('error', `Filter rule "${analysisFilterRule.name}" ${problem}.`);
      return;
    }
    const transcriptionState = transcriptionStateFromTerm(term);
    const geneIds = transcriptionState ? geneIdsForAnalysisRule(analysisFilterRule) : undefined;
    if (transcriptionState && (!geneIds || geneIds.length === 0)) {
      reportFilter('error', `Filter rule "${analysisFilterRule.name}" needs a selected gene.`);
      return;
    }
    // Molecule metric ('value', between) and hub hit terms read no layer and send no size rule.
    const fields = filterRuleRequestFields(analysisFilterRule);
    const sortLayer = transcriptionState || fields.layerFree ? undefined : layerFromSortTerm(term) ?? undefined;
    const rulePayload = !fields.layerFree && fields.metric === 'count'
      ? rulePayloadFromSortTerm(term)
      : undefined;
    const combine = analysisFilterRule.combine === 'and';

    try {
      const responses = await Promise.all(groups.map(group => filterReadsByAnalysisRule(
        group.chrom, group.start, group.end, spanningOnly, group.datasetIds, {
        metric: fields.metric,
        operator: fields.operator,
        threshold: fields.threshold,
        thresholdMax: fields.thresholdMax,
        moleculeMetric: fields.moleculeMetric,
        featureHub: fields.featureHub,
        rule: rulePayload,
        peakRegions: group.peakRegions.length > 0 ? group.peakRegions : undefined,
        scopeWindows: group.windows,
        layer: sortLayer,
        transcriptionState,
        geneIds,
        sampleSeed: analysisSampleSeed,
        // A panel on another assembly: its genes and chromosomes.
        panelGenome: group.genome ?? null,
      })));

      // Superseded, or the view moved on (navigation clears filters): these read
      // IDs describe the old region and would hide valid reads here.
      // Each group is checked against where its panels are now (the main
      // locus for those following it): in Each panel navigates the main locus
      // doesn't move, and a panel moved meanwhile keeps its own reads.
      const now = useBrowserStore.getState();
      if (!isCurrentFilterRequest(request)) return;
      const shown = groups.map(group => groupStillShown(group, now.panels, { chrom: now.chrom, start: now.start, end: now.end }));
      if (!shown.some(Boolean)) return;
      seedHistoryBaseline(useBrowserStore.getState(), 'Before read filter', 'filtering');
      let kept = 0, total = 0;
      const filteredKeys = new Set<string>();
      groups.forEach((group, i) => {
        if (!shown[i]) return;
        for (const [dsId, result] of Object.entries(responses[i].results)) {
          for (const sk of (group.stateKeysByDataset[dsId] ?? [])) {
            filteredKeys.add(sk);
            // 'and': only the reads the panel's current filter keeps too (no filter: all of them).
            const current = combine ? now.filteredReadIds[sk] : null;
            const ids = intersectWithCurrentFilter(result.read_ids, current);
            useBrowserStore.getState().setFilteredReadIds(sk, ids, {
              target: 'analysis-filter',
              label: analysisFilterLabel(analysisFilterRule.name, current ? now.readFilterSources[sk] ?? {} : null),
            });
            if (combine) {
              kept += ids.size;
              total += current ? current.size : result.total ?? 0;
            }
          }
          if (combine) continue;
          kept += result.filtered ?? result.read_ids.length;
          total += result.total ?? 0;
          if (DEBUG) console.log(`Filtered ${dsId} at ${group.chrom}:${group.start}-${group.end}: ${analysisFilterRule.name}, reads=${result.filtered}/${result.total}`);
        }
      });

      useBrowserStore.getState().setFootprintFilterKey(null);
      useBrowserStore.getState().pushSnapshot(`Filter by ${analysisFilterRule.name}`);
      const filterName = combine ? `${analysisFilterRule.name} (within the current filter)` : analysisFilterRule.name;
      reportFilter(kept > 0 ? 'done' : 'note', total > 0
        ? `${filterName}: kept ${formatShare(kept, total, 'reads', { pct: true })}.`
        : `${filterName}: applied.`,
      // The panels it filtered (not the ones skipped or moved meanwhile): the line says so once they have closed.
      now.panels.filter(p => p.contentType === 'dataset' && filteredKeys.has((p.stateKey ?? p.datasetId)!)).map(p => p.id));
    } catch (err) {
      if (!isCurrentFilterRequest(request)) return;
      console.error('Analysis filter failed:', err);
      reportFilter('error', `Filter failed: ${err instanceof Error ? err.message : String(err)}`);
    }
  }, [analysisSampleSeed, chrom, datasets, end, geneIdsForAnalysisRule, layerFromSortTerm, panels, peakModes, rulePayloadFromSortTerm, selectedDatasets, selectedGenes, selectedPeaks, spanningOnly, start, transcriptionStateFromTerm]);

  const handleClearFilter = useCallback(() => {
    // Supersedes pending filters, the UI's and Copilot's alike.
    invalidateFilterRequests();
    const datasetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);
    const keyMap = getStateKeyMap(selectedDatasets, panels, datasets);
    const state = useBrowserStore.getState();
    const hasFilter = datasetIds.some(dsId =>
      // An applied filter that matched nothing (an empty set) is still one to clear.
      (keyMap[dsId] ?? [dsId]).some(sk => state.filteredReadIds[sk] != null)
    );
    if (!hasFilter && !state.footprintFilterKey) return;
    seedHistoryBaseline(state, 'Before clearing read filter', 'filtering');
    for (const dsId of datasetIds) {
      for (const sk of (keyMap[dsId] ?? [dsId])) {
        useBrowserStore.getState().setFilteredReadIds(sk, null);
      }
    }
    useBrowserStore.getState().setFootprintFilterKey(null);
    useBrowserStore.getState().pushSnapshot('Clear read filter');
  }, [datasets, panels, selectedDatasets]);

  // Autozoom - find optimal window with most spanning reads
  const handleAutozoom = useCallback(async () => {
    // A meta-locus's view is its one virtual locus (no other window to zoom to).
    if (datasets.length === 0 || isMetaChrom(useBrowserStore.getState().chrom)) return;

    const datasetIds = getTargetDatasetIds(selectedDatasets, panels, datasets);

    try {
      useBrowserStore.getState().setLoading(true);
      const res = await autozoom(
        chrom, start, end,
        spanningOnly,
        datasetIds,
        autozoomDistance,
        5
      );

      if (res.success && res.start !== undefined && res.end !== undefined) {
        if (DEBUG) console.log(`Autozoom: ${res.chrom}:${res.start}-${res.end} (${res.spanning_reads} spanning reads)`);
        useBrowserStore.getState().setViewport(res.chrom || chrom, res.start, res.end);
        const warning = (res as { warning?: string }).warning;
        if (warning) useBrowserStore.getState().setNavigationNotice(warning);   // some inputs unreadable (Codex r5 M4)
      } else {
        if (DEBUG) console.log(`Autozoom failed: ${res.message || 'Unknown error'}`);
        // A region the filters leave empty is a neutral outcome, not an error (owner decision 2; Codex r3 M1).
        const warning = (res as { warning?: string }).warning;
        // Shown as a passing notice beside the navigation controls, not the error banner (Codex r4 M2); an unreadable
        // input is named on an unsuccessful search too (Codex r6 M3).
        if (warning) useBrowserStore.getState().setError(`${res.message || 'No optimal window found'}. ${warning}`);
        else if ((res as { empty?: boolean }).empty) useBrowserStore.getState().setNavigationNotice(res.message || 'No reads pass the current filters in the search region.');
        else useBrowserStore.getState().setError(res.message || 'No optimal window found');
      }
    } catch (err) {
      console.error('Autozoom failed:', err);
      useBrowserStore.getState().setError('Autozoom failed');
    } finally {
      useBrowserStore.getState().setLoading(false);
    }
  }, [chrom, start, end, datasets, selectedDatasets, panels, spanningOnly, autozoomDistance]);

  // The command bus (menu bar, command palette): the sidebar's Autozoom and Copy Link, the Filter group's Clear.
  useAppCommand('autozoom', () => { if (datasets.length === 0 || isMetaChrom(useBrowserStore.getState().chrom)) return false; void handleAutozoom(); return true; });
  useAppCommand('copy-link', () => { handleCopyLink(); return true; });
  useAppCommand('clear-read-filter', () => { handleClearFilter(); return true; });

  // Analysis panels are opened explicitly: Cmd+click on target element, or via sidebar.
  // No auto-open effects — they were too disruptive.

  // Pending cluster restore — apply saved clustering after cross-viewport navigation
  const pendingClusterRestore = useBrowserStore(s => s.pendingClusterRestore);
  useEffect(() => {
    if (!pendingClusterRestore || loading) return;
    const state = useBrowserStore.getState();
    const saved = state.savedClusters.find(sc => sc.id === pendingClusterRestore);
    if (!saved) {
      state.setPendingClusterRestore(null);
      return;
    }
    // Wait for reads to be loaded (at least one dataset has activeReadIds)
    const hasLoaded = Object.values(state.activeReadIds).some(ids => ids.length > 0);
    if (!hasLoaded) return;

    // Remap datasetId → stateKey(s) (each panel's own result where saved) and apply
    const { assignments: newAssignments, order: newOrder, labelSpace: newLabelSpaces, preparationSamples: restoredPrepSamples, appliedKeys } = savedClusterStateForPanels(saved, state);

    const customRuleId = state.getCustomRuleId();
    const restoredCustomPeaks = saved.customPeaks.map((p, i) => ({
      start: p.start, end: p.end, index: 0, layer: 0, isCustom: true as const,
      ...(p.chrom ? { chrom: p.chrom } : {}),
    }));

    // Write custom peaks through the peaksByRule system
    state.setPeaksByRule(customRuleId, restoredCustomPeaks);

    useBrowserStore.setState({
      ...restoredClusteringState(saved, useBrowserStore.getState(), newAssignments, restoredPrepSamples, appliedKeys),
      clusterAssignments: newAssignments,
      clusterOrder: newOrder,
      clusterLabelSpace: newLabelSpaces,
      clusterPatterns: saved.patterns,
      clusterPeakRegions: saved.peakRegions,
      clusterWindowPeaks: saved.windowPeaks ?? null,
      selectedPeaks: new Set(saved.selectedPeakIndices),
      peakModes: saved.peakModes as Record<number, any>,
      clusterMethod: saved.clusterMethod,
      clusterK: saved.clusterK,
      clusterResolution: saved.clusterResolution ?? 1,
      subnucleosomalThreshold: saved.subnucleosomalThreshold,
      accessibilityThreshold: saved.accessibilityThreshold,
      pendingClusterRestore: null,
    } as any);
    // An undo step of its own (Redo after Undo brings the clusters back too).
    useBrowserStore.getState().pushSnapshot(`Restore clustering ${saved.name}`, { kind: 'clustering' });
  }, [pendingClusterRestore, loading, activeReadIds]);

  return (
    <div
      data-browser-root
      data-workspace={workspaceView}
      className="h-full flex flex-col relative overflow-y-auto"
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
    >
      {/* Drag-and-drop overlay */}
      {dragOver && (
        <div className="absolute inset-0 z-50 bg-blue-500/10 border-4 border-dashed border-blue-500 rounded-lg flex items-center justify-center pointer-events-none">
          <div className="bg-white dark:bg-gray-800 rounded-xl px-8 py-6 shadow-xl text-center">
            <div className="text-3xl mb-2 text-blue-500">
              <svg xmlns="http://www.w3.org/2000/svg" className="inline h-10 w-10" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                <path strokeLinecap="round" strokeLinejoin="round" d="M7 16a4 4 0 01-.88-7.903A5 5 0 1115.9 6L16 6a5 5 0 011 9.9M15 13l-3-3m0 0l-3 3m3-3v12" />
              </svg>
            </div>
            <div className="text-lg font-semibold text-gray-700 dark:text-gray-200">Drop files to load</div>
            <div className="text-sm text-gray-500 dark:text-gray-400 mt-1">BAM, BigBed, BigWig, BED, GTF, GFF3, cool/mcool, or a saved session (.json)</div>
          </div>
        </div>
      )}
      {/* Crash recovery banner — disabled in public mode (no session save) */}
      {!publicMode && !isSandboxPage() && <CrashRecoveryBanner />}
      {!isRenderMode && <GenomeMismatchBanner />}
      {!isRenderMode && <ReferenceNotices />}
      {!isRenderMode && <PreviewSessionPrompt />}
      {!publicMode && !isRenderMode && !isSandboxPage() && <DafRunHost />}
      {!publicMode && !isRenderMode && !isSandboxPage() && <LibraryHost />}
      {!isRenderMode && <RegionsHost />}
      {/* A tour tab: its own sandbox session */}
      {(isSandboxPage() || isWorkspacePage()) && !isRenderMode && <SandboxBanner />}

      {/* Row 1: NavBar — search + zoom + utilities. Figure renders show only the tracks. */}
      {!isRenderMode && (<>
      <div data-testid="scaled-main-controls" style={{ zoom: chromeZoom }} className="shrink-0">
      <NavBar
        loading={loading}
        scanning={scanning}
        clustering={clustering}
        onExport={openExportFigure}
        onExportData={openExportData}
        onShowShortcuts={() => setShowShortcuts(true)}
        history={<div className="flex items-center"><HistoryQuickControls /><CheckpointToolbarButton /></div>}
      >
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-1 gap-y-1" data-toolbar-set="navigation">
          <NavigationModeToggle />
          {/* Each panel navigates: the main locus controls are off (each panel has its own). */}
          <fieldset
            disabled={perPanelNavigation}
            className={`contents${perPanelNavigation ? ' [&>*]:opacity-40' : ''}`}
            data-testid="main-navigation-controls"
            aria-describedby={perPanelNavigation ? 'per-panel-nav-reason' : undefined}
          >
          {perPanelNavigation && <span id="per-panel-nav-reason" className="sr-only">{PER_PANEL_NAV_REASON}</span>}
          {/* The meta-locus (a virtual contig) has no chromosome list or genome map. */}
          {!isMetaChrom(chrom) && <ChromSelector />}
          {!isMetaChrom(chrom) && <button
            onClick={() => useBrowserStore.getState().toggleGenomeOverview()}
            className={`flex items-center gap-1 rounded px-1.5 py-1 text-[11px] transition-colors ${showGenomeOverview ? 'text-blue-600 bg-blue-500/10 dark:text-blue-300' : 'text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-200 hover:bg-black/5 dark:hover:bg-white/10'}`}
            title={`${showGenomeOverview ? 'Hide' : 'Show'} genome map (G)`}
            aria-label={`${showGenomeOverview ? 'Hide' : 'Show'} genome map`}
            aria-pressed={showGenomeOverview}
            data-testid="coverage-map-toggle"
          >
            <BarChart size={13} />
            <span className="hidden min-[1700px]:inline">Genome map</span>
          </button>}
          <SmartSearchInput disabled={perPanelNavigation} disabledReason={PER_PANEL_NAV_REASON} />
          <MetaLocusControls />
          <ZoomControls />
          </fieldset>
          <ViewToggles navDisabled={perPanelNavigation} />
        </div>
      </NavBar>

      {/* Optional chromosome-wide coverage navigation. Off reserves no space. */}
      {showGenomeOverview && !isMetaChrom(chrom) && <GenomeOverview />}
      <SessionExpiredBanner />
      <MetaLocusProgressStrip />

      {/* Row 2: Operations toolbar — read/display layers, clustering, datasets. */}
      <div
        className="relative z-[35] bg-white/85 dark:bg-dark-bg/85 backdrop-blur-[20px] border-b border-line/80 dark:border-white/10 px-1.5 pb-1 pt-0.5 sm:px-2 shadow-toolbar dark:shadow-toolbar-dark"
        data-testid="operations-toolbar"
      >
        <div className="flex items-start gap-2">
          {/* In Plots the read tools fold away (still mounted); Browser · Hub · Plots is in the icon strip. */}
          <div className={plotsView ? 'hidden' : 'contents'} data-testid="operations-read-tools">
          <ClusterPanel
            onCluster={handleCluster}
            onSort={handleSort}
            sorting={sorting}
            onFilter={handleFilter}
            onClearFilter={handleClearFilter}
            onScanPeaks={handleScanPeaks}
            scanning={scanning}
            scanNote={scanStopped}
            clustering={clustering}
          />
          </div>

          {/* Layout / Equal widths and Tour sit at the right of the analysis strip,
              keyboard shortcuts and Reset view with the toolbar's utility icons,
              so this row holds only the read tools. */}
        </div>
      </div>

      </div>

      </>)}

      {!isRenderMode && <AnalysisProgressLine />}
      {!isRenderMode && <RunResultLines />}

      {error && !isRenderMode && (
        <ErrorBanner error={error} action={errorAction} onDismiss={() => setBrowserError(null)} />
      )}

      <div className="flex-1 min-h-[240px] overflow-hidden relative flex flex-row" data-testid="tracks-region">
        <div className="flex-1 overflow-hidden relative bg-white">
          <TrackContainer
            onScanPeaks={handleScanPeaks}
            scanning={scanning}
          />
          {!isRenderMode && <StartupOverlay />}
          {/* A workspace over the reads (Plots: P, the Feature hub: H; Esc back): the reads stay mounted underneath, scroll and all. */}
          {plotsView && !isRenderMode && (
            <Suspense fallback={<div className="absolute inset-0 z-[40] bg-surface-sunken dark:bg-dark-bg" data-testid="plots-loading" />}>
              {workspaceView === 'hub' ? <HubWorkspace /> : <PlotsWorkspace />}
            </Suspense>
          )}
        </div>

        {!isRenderMode && <Sidebar
          onExport={openExportFigure}
          onCopyLink={handleCopyLink}
          linkCopied={linkCopied}
          onAutozoom={handleAutozoom}
        />}
      </div>

      {/* Export Panel Modal */}
      {showExportPanel && (
        <ExportPanel onClose={() => setShowExportPanel(false)} />
      )}
      {showExportDataDialog && (
        <ExportDataDialog onClose={() => setShowExportDataDialog(false)} />
      )}

      {/* Keyboard Shortcuts Modal */}
      <KeyboardShortcutsModal open={showShortcuts} onClose={() => setShowShortcuts(false)} />
      {/* The command palette (⌘K / Ctrl+K): every action, panel and setting, and Go to a locus or gene. */}
      {!isRenderMode && <CommandPaletteHost />}
      {/* Floating quick-ask Copilot guide bubble (⌘J / Ctrl+J). */}
      {!isRenderMode && !publicMode && <CopilotQuickBubbleHost />}
      {!isRenderMode && !publicMode && <MetaLocusDialog />}
      {!isRenderMode && <SplitPanelsDialogHost />}
      {!isRenderMode && !publicMode && <PopOutPicker />}
      {!isRenderMode && !publicMode && <CheckpointDrawer />}
      {/* Plugin packs' background hooks and dialogs (plugins/browserHosts.tsx). */}
      <BrowserHosts renderMode={Boolean(isRenderMode)} />
      {!publicMode && <ServerFileBrowserHost />}
      {!publicMode && <SessionRestoreHost />}
      {!publicMode && !isLabServerPage() && <ConnectClusterHost />}
    </div>
  );
}
