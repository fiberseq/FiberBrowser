import { projectionForSave } from '../utils/projectionExport';
import { getGenomeDeclarations } from '../api/reference';
import { useEffect, useRef } from 'react';
import { useBrowserStore } from '../stores/browserStore';
import { serializeState } from '../stores/historySlice';
import { hasRestoredWork, loadAutoSave, saveAutoSave } from '../stores/historyStorage';
import type { SerializedState } from '../stores/historySlice';
import { autoSaveHasWork } from '../components/controls/CrashRecoveryBanner';
import { closedDatasetReference } from '../stores/panelGenomeStore';
import { getLaunchInfo, lastSessionSuperseded, launchOfferPending, useLaunchUiStore } from '../utils/launchSession';
import { isSandboxPage } from '../utils/sandbox';
import { isPublicMode } from '../utils/publicMode';
import { isPublicServerPage } from '../utils/publicServerFlag';
import { useReadActionsStore } from '../stores/readActionsStore';
import { extensionKeys } from '../stores/storeExtensions';
import { galleryForSave, useGalleryStore } from '../features/plots/gallery';
import { metaLocusSessionPayload, useMetaLocusStore } from '../features/metaLocus/metaLocusStore';
import { getWorkspaceGeneration, isRestoringCheckpoint } from '../features/checkpoints/workspaceGeneration';
import { sessionRestoresInFlight } from '../utils/sessionRestore';
import { useCheckpointStore } from '../stores/checkpointStore';

const AUTO_SAVE_INTERVAL_MS = 30_000; // 30 seconds (periodic background tick)
const CHANGE_DEBOUNCE_MS = 1500;       // commit shortly after catalog/cart changes
const VIEWPORT_DEBOUNCE_MS = 4000;     // the locus a reopened session comes back at
/** Moving around: saved after a pause, so a quit reopens where you were. */
export const AUTO_SAVE_VIEWPORT_KEYS = ['chrom', 'start', 'end'] as const;
export const AUTO_SAVE_WATCHED_KEYS = [
  // A genome declared for a FASTA (api/reference.declareGenome bumps it).
  'referenceRevision',
  'signalFilters',
  'clusterPreparationCount', 'clusterPreparationSamples', 'analysisSampleCount',
  'analysisSampleSeed',
  'downsampleCount',
  'readDisplayMode',
  'allReadsDisplayCap',
  'backgroundReadCap',
  'spanningOnly',
  'clusterAssignments',
  'clusterOrder',
  'clusterLabelSpace',
  'clusterOrderScope',
  'clusterPatterns',
  'clusterCentroids',
  'clusterPeakWidths',
  'clusterModelLabelSpace',
  'clusterModelSignature',
  'clusterModelFitKeys',
  'clusterMetricCohort',
  'clusterPeakRegions',
  'clusterWindowPeaks', 'clusterMatchedRun',
  'clusterTreeNodes',
  'clusterTreeRootIds',
  'activeClusterTreeNodeId',
  'clusterFeatureRules',
  'analysisSortRules',
  'analysisFilterRules',
  'readSortOrder',
  'filteredReadIds',
  'clusterFocus',
  'readStateDetails',
  'peakRules',
  'peaksByRule',
  'peaksLocked',
  'selectedPeaks',
  'selectedDatasets',
  'selectedReadIds',
  'selectedGenes',
  'transcriptionStateFilters',
  'activeColormap',
  'footprintGroups',
  'selectedFeatures',
  'pinnedMotifs',
  'motifScoreMode',
  'motifPValue',
  'customMotifs',
  'captureRegions',
  'capturePadding',
  'navigatorRegions',
  'catalog',
  'compositeTracks',
  'savedTracks',
  'enabledModTypes',
  'cachedLayerTypes',
  'clickTargetLayer',
  'footprintAnalysisLayer',
  'panels',
  'showHiddenTrackStrip',
  'hiddenStripPanels',
  'analysisStripCollapsed',
  'cooccClusterSelections',
  'readRowHeight',
  'readSeparatorMode',
  'readSeparatorMinHeight',
  'readSeparatorWidth',
  'maxRegionForReads',
  // The Highlight group's highlights (an add, rename, recolour or removal is saved at once).
  'highlights',
  // A new Projection map.
  'readProjection',
] as const;

/** Worth offering back after a reload: anything the user did (undo
 * history), or analysis the restore check recognises. */
export function entryHasWork(entry: { state: SerializedState; acted?: boolean } | null): boolean {
  return Boolean(entry && (entry.acted || autoSaveHasWork(entry.state)));
}

/**
 * Save the current page for crash recovery. A page with nothing done yet
 * (a fresh load, or just a genome/FASTA loaded) never replaces a save that
 * has work in it: that work would be gone after the next reload.
 */
let saveQueue: Promise<void> = Promise.resolve();

export function autoSaveNow({ required = false }: { required?: boolean } = {}): Promise<void> {
  // Queue the whole operation, including capture: a required update save drains
  // earlier requests before reading the final state, and no older write can follow it.
  const save = saveQueue.then(() => performAutoSave(required));
  // A failed save still rejects its caller, but must not block subsequent saves.
  saveQueue = save.catch(() => {});
  return save;
}

async function performAutoSave(required: boolean): Promise<void> {
  // A session or checkpoint being restored is half there: the saved copy stays until the
  // restore is done (it saves itself then).
  if (useLaunchUiStore.getState().restoring || isRestoringCheckpoint() || sessionRestoresInFlight() > 0) {
    if (required) throw new Error('Wait for the session to finish reopening before updating.');
    return;
  }
  // Capture workspace identity synchronously WITH serialized state BEFORE any await so a
  // concurrent replacement/project switch during awaits can NEVER pair older serialized state
  // with newer project/checkpoint/generation metadata (R13-H14)!
  const snapGen = getWorkspaceGeneration();
  const snapCkpt = useCheckpointStore.getState();
  const snapProjectId = snapCkpt.projectId ?? null;
  const snapActiveCheckpointId = snapCkpt.activeCheckpointId ?? null;
  const isIdentityStillCurrent = (): boolean => {
    if (useLaunchUiStore.getState().restoring || isRestoringCheckpoint() || sessionRestoresInFlight() > 0) {
      return false;
    }
    const curCkpt = useCheckpointStore.getState();
    return (
      getWorkspaceGeneration() === snapGen
      && (curCkpt.projectId ?? null) === snapProjectId
      && (curCkpt.activeCheckpointId ?? null) === snapActiveCheckpointId
    );
  };

  const state = useBrowserStore.getState();
  const serialized = withDatasetReferences(serializeState(state));
  // R15-H08 / R16-H08: Persist completed cluster refill membership in IndexedDB autosave (matching collectFrontendState)
  // and flag any in-flight/incomplete refill. NEVER silently drop completed refill results if serialization or
  // pending-state evaluation throws: fail required autosaves or mark the snapshot explicitly ineligible!
  try {
    const { serializeClusterRefills } = await import('../features/checkpoints/refillPersistence');
    const { useReadActionsStore } = await import('../stores/readActionsStore');
    const { refillPendingKeys } = await import('../features/clusterRefill/awaitRefill');
    const hidden = useReadActionsStore.getState().excludedReadIds as Record<string, Set<string>>;
    const savedRefills = serializeClusterRefills(state, hidden);
    if (savedRefills && Object.keys(savedRefills).length > 0) {
      serialized.savedClusterRefills = savedRefills;
    }
    const panelKeys = (state.panels ?? [])
      .filter(p => p.contentType === 'dataset' && p.datasetId)
      .map(p => p.stateKey ?? p.datasetId!);
    if (refillPendingKeys(state, panelKeys, hidden).length > 0) {
      serialized.incompleteRefillPending = true;
    }
  } catch (err) {
    if (required) {
      throw new Error(`Could not serialize cluster refill state for autosave: ${String(err)}`);
    }
    serialized.incompleteRefillPending = true;
  }
  // The Projection map, so "reopen last session" brings it back with its clustering (not in undo snapshots: too big).
  const projection = projectionForSave(state);
  if (projection) serialized.readProjection = projection;
  // The Plots Gallery (kept plots and their states), as a saved session carries it.
  serialized.plotsGallery = galleryForSave();
  // The open meta-locus (its pool's spec and working set): the pool is process-local, so a recovery after a restart
  // reopens it from this, as a saved session does.
  const metaLocus = metaLocusSessionPayload();
  if (metaLocus) serialized.metaLocus = metaLocus;
  // Genomes declared for custom FASTAs live on the server: a restarted server has lost them (Reopen puts them back).
  // Host-only: a public server refuses it (its visitors declare nothing), so a public page never asks.
  const declarations = isPublicMode() || isPublicServerPage() ? null : await getGenomeDeclarations().catch(error => {
    if (required) throw new Error(`Could not save reference declarations: ${String(error)}`);
    return null;
  });
  if (!isIdentityStillCurrent()) {
    if (required) throw new Error('Workspace changed while saving; retry.');
    return;
  }
  if (declarations && declarations.length) serialized.genomeDeclarations = declarations;
  // Moving around alone isn't work to offer back.
  const acted = hasRestoredWork() || (state._historyStack ?? []).some(snapshot => snapshot.kind !== 'navigation');
  // The last session is being offered back: keep it until something is done here.
  if (!acted && launchOfferPending()) {
    if (!required || (await loadAutoSave())?.bootId) return;
  }
  if (!acted && !autoSaveHasWork(serialized) && !lastSessionSuperseded() && entryHasWork(await loadAutoSave())) return;
  const launch = await getLaunchInfo();
  if (required && !launch) throw new Error('Could not read session launch information.');
  // Revalidate workspace identity & restoring flags after all awaits BEFORE writing (R13-H14).
  if (!isIdentityStillCurrent()) {
    if (required) throw new Error('Workspace changed while saving; retry.');
    return;
  }
  const meta = (snapProjectId || snapActiveCheckpointId || snapGen !== null)
    ? {
        projectId: snapProjectId,
        activeCheckpointId: snapActiveCheckpointId,
        workspaceGeneration: snapGen,
      }
    : undefined;
  if (meta) {
    await saveAutoSave(serialized, acted, launch?.boot_id ?? null, required, meta);
  } else {
    await saveAutoSave(serialized, acted, launch?.boot_id ?? null, required);
  }
}

/** Each dataset with the reference of its own it is on (a panel genome): a
 * session reopened on a restarted server attaches it again. */
export function withDatasetReferences(serialized: SerializedState): SerializedState {
  if (!serialized.datasets?.length) return serialized;
  return {
    ...serialized,
    datasets: serialized.datasets.map(d => {
      const reference = closedDatasetReference(d.id);
      return reference ? { ...d, reference } : d;
    }),
  };
}

function commit() {
  const state = useBrowserStore.getState();
  // Save when there's anything worth restoring — datasets, catalog entries,
  // or composite tracks beyond the seeded default. Without this, loading
  // bigwigs (no BAM) never triggered an autosave and the catalog was lost
  // on every reload.
  const hasContent =
    state.datasets.length > 0 ||
    state.catalog.length > 0 ||
    state.compositeTracks.some(c => c.id !== '__default_metaprofile__') ||
    state.savedTracks.length > 0;
  if (hasContent) void autoSaveNow();
}

/**
 * Auto-saves the current state to IndexedDB:
 *   - Every 30 seconds (background tick).
 *   - 1.5s after any change to reproducibility-critical analysis state.
 *   - 4s after the view moves (a reopened session comes back at that locus).
 *
 * The change-triggered save makes analysis/cart/session edits durable as soon
 * as they're created, instead of relying on the next 30s tick. Mount once at
 * the top.
 */
export function useAutoSave() {
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const changeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (typeof window !== 'undefined' && window.__FIBERBROWSER_RENDER_MODE) return;
    // A tour tab (sandbox) is throwaway: its saves would replace the session the
    // next launch offers back (one IndexedDB per origin).
    if (isSandboxPage()) return;
    timerRef.current = setInterval(commit, AUTO_SAVE_INTERVAL_MS);

    // Subscribe to session-critical changes; commit on a short debounce so
    // bursts of UI edits collapse to a single write.
    const unsub = useBrowserStore.subscribe((state, prev) => {
      const changed = AUTO_SAVE_WATCHED_KEYS.some(key => state[key] !== prev[key])
        // Plugin packs' saved state (stores/storeExtensions.ts).
        || extensionKeys().some(key => (state as unknown as Record<string, unknown>)[key] !== (prev as unknown as Record<string, unknown>)[key]);
      if (changed || AUTO_SAVE_VIEWPORT_KEYS.some(key => state[key] !== prev[key])) {
        if (changeTimerRef.current) clearTimeout(changeTimerRef.current);
        changeTimerRef.current = setTimeout(commit, changed ? CHANGE_DEBOUNCE_MS : VIEWPORT_DEBOUNCE_MS);
      }
    });

    // Reads hidden with "Exclude selected" (kept in the read actions store) are saved too.
    const unsubExcluded = useReadActionsStore.subscribe((state, prev) => {
      if (state.excludedReadIds === prev.excludedReadIds) return;
      if (changeTimerRef.current) clearTimeout(changeTimerRef.current);
      changeTimerRef.current = setTimeout(commit, CHANGE_DEBOUNCE_MS);
    });

    // A plot kept, renamed or removed in the Plots Gallery is saved too.
    const unsubGallery = useGalleryStore.subscribe((state, prev) => {
      if (state === prev) return;
      if (changeTimerRef.current) clearTimeout(changeTimerRef.current);
      changeTimerRef.current = setTimeout(commit, CHANGE_DEBOUNCE_MS);
    });

    // Opening, closing or resizing the meta-locus working set is saved too.
    const unsubMeta = useMetaLocusStore.subscribe((state, prev) => {
      if (state.spec === prev.spec && state.seed === prev.seed && state.count === prev.count && state.view === prev.view) return;
      if (changeTimerRef.current) clearTimeout(changeTimerRef.current);
      changeTimerRef.current = setTimeout(commit, CHANGE_DEBOUNCE_MS);
    });

    return () => {
      if (timerRef.current) clearInterval(timerRef.current);
      if (changeTimerRef.current) clearTimeout(changeTimerRef.current);
      unsub();
      unsubExcluded();
      unsubGallery();
      unsubMeta();
    };
  }, []);
}
