import { normalizeSvConflictOptions } from '../../utils/svConflicts';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useEffect, useRef, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { loadAutoSave, clearAutoSave, markRestoredWork } from '../../stores/historyStorage';
import { addDataset, getDatasets, type Dataset } from '../../api/datasets';
import { loadGenome, loadFasta, restoreGenomeDeclarations } from '../../api/reference';
import { fetchJson } from '../../api/sharedFetch';
import { deserializeSavedState, remapDatasetIds, type SerializedState, type SerializedDataset } from '../../stores/historySlice';
import { attachPanelGenome, getPanelGenomes, type PanelGenomeInfo } from '../../api/panelGenomes';
import { loadDerivedLayers } from '../../api/footprints';
import { activateConsensus, getConsensusJobs } from '../../api/consensusWorkflow';
import { derivedLayerSources } from '../../utils/datasetUndo';
import { usePanelGenomeStore } from '../../stores/panelGenomeStore';
import { toArray, toSet } from '../../stores/hydration';
import { migrateColormap, normalizeAnalysisFilterRules, normalizeAnalysisSortRules, normalizeClusterFeatureRules, normalizeTranscriptionStateFilters } from '../../stores/utils';
import { normalizeLayerToggleMap } from '../../utils/layerAliases';
import { formatTimeAgo } from '../../utils/time';
import type { AutoSaveEntry } from '../../stores/historyStorage';
import { RotateCcw } from '../ui/Icons';
import {
  decideLaunchOffer, describeSavedSession, getLastSessionPreference, getLaunchInfo,
  setLaunchOfferPending, setLaunchUi, supersedeLastSession,
  type LastSessionPreference, type LaunchInfo, type LaunchOffer, type PreviousExit,
} from '../../utils/launchSession';
import type { SavedCluster } from '../../types/clustering';
import { genomeLoadHasFasta } from '../../utils/genomeAutoload';
import { restoredReferenceConflict } from '../../utils/startupReference';
import { findChromInfo } from '../../utils/chromAliases';
import { markReferenceChosen, useReferenceNoticeStore } from '../../stores/referenceNoticeStore';
import { getStatus } from '../../api/status';
import { otherTabLive, startTabHeartbeat, stopTabHeartbeat, watchOtherTabs } from '../../utils/tabPresence';
import { restoreSavedProjection } from '../../utils/projectionExport';
import { withoutMissingPackState } from '../../api/sessionPacks';
import { clampMinSvSupport, SV_MIN_SUPPORT_DEFAULT, clampMinSvVaf, SV_MIN_VAF_DEFAULT } from '../tracks/read-track/svDrawing';
import { DEFAULT_MIN_FOOTPRINTS, normalizeMinFootprintsRelaxed } from '../../stores/uiSlice';
import { recoverExtensions } from '../../stores/storeExtensions';
import { restoreGallery } from '../../features/plots/gallery';
import { emptyPlotsWorkspace, normalizePlotsWorkspace, type PlotsWorkspaceState } from '../../features/plots/plotsState';
import { isMetaChrom, renameMetaChroms } from '../../features/metaLocus/metaChrom';
import { restoreMetaLocusSession, savedMetaPoolChrom, useMetaLocusStore, type MetaLocusSession } from '../../features/metaLocus/metaLocusStore';
import { bumpDatasetGeneration } from '../../utils/startupDatasets';
import {
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
} from '../../features/checkpoints/workspaceGeneration';
import { stampReference } from '../../utils/regionReference';
import type { CaptureRegion } from '../../types/capture';
import {
  clearRecoverySnapshot,
  getRecoveryStatus,
  type CheckpointRecoveryStatus,
  type CheckpointSummary,
} from '../../api/checkpoints';
import { useCheckpointStore } from '../../stores/checkpointStore';
import { formatCheckpointSummary } from '../../features/checkpoints/summary';

/** Normalize path for comparison (resolve trailing slashes, case on macOS). */
function normPath(p: string): string {
  return p.replace(/\/+$/, '');
}

/** JSON settings compared by value, including nested records, regardless of object key order. */
function orderedSettings(_key: string, value: unknown): unknown {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b))) : value;
}

/** The same files can be opened natively or with several different lift configurations. */
function sameDatasetConfiguration(saved: SerializedDataset, loaded: Dataset): boolean {
  // Older ordinary BAM snapshots and servers did not always include data_type.
  if ((saved.data_type ?? 'bam') !== (loaded.data_type ?? 'bam')) return false;
  const a = saved.live_lift;
  const b = loaded.live_lift;
  if (!a || !b) return !a && !b;
  return normPath(a.manifest) === normPath(b.manifest)
    && JSON.stringify([...a.haplotypes].sort()) === JSON.stringify([...b.haplotypes].sort())
    && JSON.stringify(a.settings, orderedSettings) === JSON.stringify(b.settings, orderedSettings);
}

/**
 * Reconcile saved datasets with current backend state.
 * - Matches existing backend datasets by paths, type and lift configuration (avoids duplicates)
 * - Only adds datasets not already on the backend
 * - Returns the final dataset list + an ID mapping (saved ID → actual ID)
 */
async function reconcileDatasets(
  savedDatasets: SerializedDataset[],
  problems: string[] = [],
  hasGenerationChanged: () => boolean = () => false,
): Promise<{
  datasets: any[];
  idMap: Record<string, string>;
  aborted?: boolean;
}> {
  // 1. Get currently loaded datasets from backend
  const { datasets: currentDatasets } = await getDatasets();
  if (hasGenerationChanged()) return { datasets: [], idMap: {}, aborted: true };

  // 2. Match saved datasets to existing or add missing ones
  const idMap: Record<string, string> = {};
  const addedIds = new Set<string>();
  // Each loaded dataset stands for one saved dataset at most: two saved
  // datasets of the same file (opened twice, each with its own reference or
  // analysis) must not both land on one.
  const taken = new Set<string>();

  for (const saved of savedDatasets) {
    if (hasGenerationChanged()) return { datasets: [], idMap, aborted: true };
    if (!saved.paths || saved.paths.length === 0) continue;

    // Reuse a backend dataset only when it holds exactly the saved files: a
    // merged [A, B] isn't restored by a loaded A alone. The saved dataset's
    // own id first (the same server run).
    const free = currentDatasets.filter(d => !taken.has(d.id) && sameDatasetConfiguration(saved, d));
    const sameId = free.find((d: { id: string }) => d.id === saved.id);
    const existingDs = (sameId && matchSavedDataset(saved.paths, [sameId])) || matchSavedDataset(saved.paths, free);

    if (existingDs) {
      // Dataset already on backend — just record the ID mapping
      idMap[saved.id] = existingDs.id;
      taken.add(existingDs.id);
      // A restarted server opened it from its files (no molecule provenance): declare the saved one again.
      const have = existingDs as { molecule_groups?: [string, string][]; joint_dedup?: string };
      if (!saved.live_lift && (JSON.stringify(have.molecule_groups ?? []) !== JSON.stringify(saved.molecule_groups ?? [])
          || (have.joint_dedup ?? 'off') !== (saved.joint_dedup ?? 'off'))) {
        try {
          const { restoreMoleculeProvenance } = await import('../../utils/datasetUndo');
          await restoreMoleculeProvenance(saved, existingDs);
        } catch (e) {
          console.warn(`Crash recovery: could not restore the molecule provenance of ${saved.id}`);
          problems.push(`molecule provenance of ${saved.label || saved.id} (${e instanceof Error ? e.message : String(e)})`);
        }
      }
      continue;
    }

    // Not on backend — recheck workspace generation right before mutating backend (R12-H13)!
    if (hasGenerationChanged()) return { datasets: [], idMap, aborted: true };
    try {
      const pathArg = saved.paths.length === 1 ? saved.paths[0] : saved.paths;
      const result = saved.live_lift
        ? await (await import('../../features/liveLift/api')).addLiveLiftDataset({
          paths: saved.paths, label: saved.label, manifest: saved.live_lift.manifest,
          haplotypes: saved.live_lift.haplotypes, settings: saved.live_lift.settings,
        })
        : await addDataset(pathArg, saved.label);
      if (result.success && result.dataset) {
        idMap[saved.id] = result.dataset.id;
        addedIds.add(result.dataset.id);
        taken.add(result.dataset.id);
        // A native dataset's shared-molecule groups and joint dedup policy (the final list below shows them).
        try {
          const { restoreMoleculeProvenance } = await import('../../utils/datasetUndo');
          await restoreMoleculeProvenance(saved, result.dataset);
        } catch (e) {
          console.warn(`Crash recovery: could not restore the molecule provenance of ${saved.id}`);
          problems.push(`molecule provenance of ${saved.label || saved.id} (${e instanceof Error ? e.message : String(e)})`);
        }
      } else {
        const errMsg = (result as { error?: string }).error ?? 'failed to reload';
        problems.push(`dataset ${saved.label || saved.id} (${errMsg})`);
      }
    } catch (e) {
      console.warn(`Crash recovery: failed to reload dataset ${saved.id}`);
      problems.push(`dataset ${saved.label || saved.id} (${e instanceof Error ? e.message : String(e)})`);
    }
  }

  // 3. Fetch final dataset list from backend (includes both CLI and newly added)
  const { datasets: finalDatasets } = await getDatasets();

  // 4. Restore colors from saved state
  for (const saved of savedDatasets) {
    const actualId = idMap[saved.id];
    if (actualId) {
      const target = finalDatasets.find((d: any) => d.id === actualId);
      if (target) target.color = saved.color;
    }
  }

  return { datasets: finalDatasets, idMap };
}

/** The loaded dataset made of exactly these files (order-insensitive), if any. */
export function matchSavedDataset<D extends { paths?: string[] | null }>(savedPaths: string[], loaded: D[]): D | undefined {
  const want = [...new Set(savedPaths.map(normPath))].sort();
  return loaded.find(ds => {
    const have = [...new Set((ds.paths || []).map(normPath))].sort();
    return have.length === want.length && have.every((p, i) => p === want[i]);
  });
}

/** Remap keys in a Record using an ID mapping. */
/** Saved clusterings keyed by the recovered datasets' IDs (panel keys too). */
export function remapSavedClusters(saved: readonly SavedCluster[], idMap: Record<string, string>): SavedCluster[] {
  const remapPrep = (prep: NonNullable<SavedCluster['preparationSamples']>[string]) => ({
    ...prep,
    ...(prep.dataset_id ? { dataset_id: remapId(prep.dataset_id, idMap) } : {}),
    ...(prep.result_key ? { result_key: remapId(prep.result_key, idMap) } : {}),
  });
  return saved.map(entry => ({
    ...entry,
    assignments: remapRecord(entry.assignments ?? {}, idMap),
    order: remapRecord(entry.order ?? {}, idMap),
    ...(entry.labelSpaces ? { labelSpaces: remapRecord(entry.labelSpaces, idMap) } : {}),
    ...(entry.preparationSamples ? {
      preparationSamples: Object.fromEntries(
        Object.entries(remapRecord(entry.preparationSamples, idMap)).map(([k, v]) => [k, remapPrep(v)]),
      ),
    } : {}),
    ...(entry.panelResults ? {
      panelResults: entry.panelResults.map(result => ({
        ...result,
        datasetId: remapId(result.datasetId, idMap),
        stateKey: remapId(result.stateKey, idMap),
        ...(result.preparationSample ? { preparationSample: remapPrep(result.preparationSample) } : {}),
      })),
    } : {}),
  }));
}

/** A dataset id or a state key (`<id>` or `<id>:…`) under the recovered ids. */
function remapId(id: string, idMap: Record<string, string>): string {
  if (Object.prototype.hasOwnProperty.call(idMap, id)) return idMap[id];
  const colon = id.indexOf(':');
  const head = colon > 0 ? id.slice(0, colon) : '';
  return head && Object.prototype.hasOwnProperty.call(idMap, head) ? idMap[head] + id.slice(colon) : id;
}

function remapRecord<V>(rec: Record<string, V>, idMap: Record<string, string>): Record<string, V> {
  const out: Record<string, V> = {};
  for (const [k, v] of Object.entries(rec)) {
    out[remapId(k, idMap)] = v;
  }
  return out;
}

type ReferencePair = { fasta: string; annotation: string | null };
/** Same FASTAs in order; with annotations, also the same annotation for each. */
const samePairs = (a: ReferencePair[], b: ReferencePair[], withAnnotations: boolean) =>
  a.length === b.length && a.every((pair, i) => pair.fasta === b[i].fasta
    && (!withAnnotations || (pair.annotation ?? null) === (b[i].annotation ?? null)));

/**
 * The saved reference, as a collection when several FASTA/annotation pairs
 * were loaded together. Left alone when the server still has it (reloading a
 * single FASTA would drop the other pairs); a collection is reloaded whole.
 */
export async function restoreReference(s: Pick<SerializedState, 'fastaPath' | 'referencePairs'>): Promise<boolean> {
  if (!s.fastaPath) return false;
  // Saved pairs only describe the reference if they start with the saved FASTA
  // (another FASTA loaded since doesn't clear them).
  const pairs = s.referencePairs && s.referencePairs.length > 0 && s.referencePairs[0].fasta === s.fastaPath
    ? s.referencePairs : null;
  let current: ReferencePair[] = [];
  try {
    current = (await fetchJson<{ pairs: ReferencePair[] }>('/api/reference_pairs')).pairs ?? [];
  } catch { /* an older server: reload below */ }
  const wanted = pairs ?? [{ fasta: s.fastaPath, annotation: null }];
  let loaded = samePairs(current, wanted, pairs != null);
  // Saved pairs (one pair included: its annotation is part of it) reload as a
  // collection; a lone FASTA reloads as a FASTA.
  if (!loaded && pairs) {
    const res = await fetchJson<{ success: boolean; error?: string }>('/api/reference_pairs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(pairs),
    });
    loaded = !!res.success;
  } else if (!loaded) {
    loaded = !!(await loadFasta(s.fastaPath)).success;
  }
  if (loaded) {
    useBrowserStore.setState({ hasFasta: true, fastaPath: s.fastaPath, referencePairs: pairs } as any);
  }
  return loaded;
}

/**
 * Restore a serialized state snapshot into the store, bypassing setViewport().
 * If the snapshot includes datasets, reconcile them with the backend first.
 */
export interface RestoreSnapshotOutcome {
  problems: string[];
  generationChanged: boolean;
}

export async function restoreSnapshot(saved: SerializedState): Promise<RestoreSnapshotOutcome> {
  const startGen = getWorkspaceGeneration();
  const startObsGen = getObservedWorkspaceGeneration();
  const hasGenerationChanged = () => {
    const curGen = getWorkspaceGeneration();
    const curObsGen = getObservedWorkspaceGeneration();
    return (
      (startGen !== null && curGen !== null && curGen !== startGen)
      || (startObsGen !== null && curObsGen !== null && curObsGen !== startObsGen)
    );
  };
  // What could not be put back: said once the rest is restored.
  const problems: string[] = [];
  // Saved by a build with plugin packs this one lacks: their panels, and the datasets only those showed, are left out
  // before anything is reopened (api/sessionPacks.ts).
  let s = withoutMissingPackState(saved);
  // 1. Reconcile datasets with backend (avoids duplicates, builds ID map)
  let idMap: Record<string, string> = {};
  if (s.datasets && s.datasets.length > 0) {
    const result = await reconcileDatasets(s.datasets, problems, hasGenerationChanged);
    if (result.aborted || hasGenerationChanged()) return { problems, generationChanged: true };
    idMap = result.idMap;
    useBrowserStore.setState({ datasets: result.datasets } as any);
    bumpDatasetGeneration();
  }

  const hasRemap = Object.keys(idMap).some(k => idMap[k] !== k);

  // 1a. Restore reference genome / FASTA on the backend first. Only a reference that
  // loaded becomes the page's: otherwise the page keeps the one the server has
  // (the saved name over another loaded reference would mislabel every locus).
  let referenceRestored = false;
  // The server was started with a reference of its own (--fasta) that is not the saved one: it stays, and the page
  // says so in one line (utils/startupReference.ts). A session file the user opens keeps its own reference.
  const serverNow = (s.currentGenome || s.fastaPath) ? await getStatus(false).catch(() => null) : null;
  const keptOut = serverNow ? restoredReferenceConflict(
    { currentGenome: s.currentGenome, fastaPath: s.fastaPath },
    { startupReference: serverNow.startup_reference, currentGenome: serverNow.current_genome ?? null, fastaPath: serverNow.fasta_path ?? null },
  ) : null;
  if (keptOut) {
    useReferenceNoticeStore.getState().setNotice(keptOut);
  } else if (s.currentGenome) {
    try {
      // Already the server's (with its FASTA, maybe the user's own): kept as it is, never loaded again (the status
      // asked above; serverGenomeLoaded's rule).
      const loaded = serverNow && serverNow.has_fasta && serverNow.current_genome === s.currentGenome ? serverNow : null;
      if (loaded) {
        referenceRestored = true;
        // The page's own FASTA label stays (the start-up hydration set it); the saved one only when it is the server's.
        const pageFasta = useBrowserStore.getState().fastaPath;
        useBrowserStore.setState({
          hasFasta: true,
          fastaPath: pageFasta ?? (s.fastaPath && s.fastaPath === loaded.fasta_path ? s.fastaPath : null),
          currentGenome: s.currentGenome,
        } as any);
      } else {
        const res = await loadGenome(s.currentGenome);
        if (res.success) {
          referenceRestored = true;
          useBrowserStore.setState({
            hasFasta: genomeLoadHasFasta(res),
            fastaPath: res.name || s.currentGenome,
            currentGenome: s.currentGenome,
          } as any);
        } else {
          problems.push(`the genome ${s.currentGenome} (${(res as { error?: string }).error ?? 'not loaded'}): load it from the genome menu`);
        }
      }
    } catch (e) {
      console.warn('Crash recovery: failed to reload genome', s.currentGenome, e);
      problems.push(`the genome ${s.currentGenome} (${e instanceof Error ? e.message : String(e)}): load it from the genome menu`);
    }
  } else if (s.fastaPath) {
    try {
      referenceRestored = await restoreReference(s);
      if (!referenceRestored) problems.push(`the reference ${s.fastaPath}: load it again (Open)`);
    } catch (e) {
      console.warn('Crash recovery: failed to reload FASTA', s.fastaPath, e);
      problems.push(`the reference ${s.fastaPath} (${e instanceof Error ? e.message : String(e)}): load it again (Open)`);
    }
  }

  // A reference put back by the user's Restore is theirs: nothing switches it on its own.
  if (referenceRestored || keptOut) markReferenceChosen();

  // 1a'. Genomes declared for custom FASTAs (motif species, TE library): before anything genome-keyed runs.
  if (s.genomeDeclarations && s.genomeDeclarations.length) {
    try {
      await restoreGenomeDeclarations(s.genomeDeclarations);
    } catch (e) {
      problems.push(`the genomes declared for custom references (${e instanceof Error ? e.message : String(e)}): declare them again`);
    }
  }

  // 1b. Datasets on a reference of their own (panel genomes): a restarted
  // server has lost it, so attach it again; its key may differ now. After the
  // main reference (Codex 1): attaching dm6 while dm6 is still the main genome
  // would only make the dataset follow the main one, which then changes.
  const genomeKeys = await restoreDatasetReferences(s.datasets ?? [], idMap, problems);

  // 1c. Layers the datasets had attached that their files don't bring back
  // (footprint classes, loaded .fiberlayers bundles).
  await restoreSavedDerivedLayers(s.datasets ?? [], idMap, problems);

  // 1d. A meta-locus whose pool comes back under another id (its datasets reopened under other ids): the pool's new
  // contig is asked first, and the saved view, clusters and selections on the old contig are renamed to it, so the
  // reopen below finds the page already on its contig and keeps them (moving there would clear them).
  {
    const savedPool = (s.metaLocus as Partial<MetaLocusSession> | undefined)?.pool_id;
    const oldChroms = [savedPool ? `meta:${savedPool}` : null, isMetaChrom(s.chrom) ? s.chrom : null];
    if (oldChroms.some(Boolean)) s = renameMetaChroms(s, await savedMetaPoolChrom(recoveredMetaPayload(s.metaLocus, idMap)), oldChroms);
  }

  // 2. The snapshot under the recovered datasets' ids (exact ids and
  // `<id>:…` state keys alike, in panels, records, cluster branches) and the
  // re-attached references' keys (panels, peaks). Everything below reads it.
  const r = renameGenomeKeys(remapDatasetIds(s, idMap), genomeKeys);
  const mapId = (id: string) => remapId(id, idMap);

  // 3. Reconstruct Sets from arrays
  const clusterAssignments = r.clusterAssignments ?? {};
  const clusterOrder = r.clusterOrder ?? {};
  const readSortOrder = r.readSortOrder ?? {};
  const readStateDetails = r.readStateDetails ?? {};
  const readFilterSources = r.readFilterSources ?? {};
  const filteredReadIds: Record<string, Set<string> | null> = {};
  for (const [k, v] of Object.entries(r.filteredReadIds ?? {})) filteredReadIds[k] = v ? toSet<string>(v) : null;
  const clusterFocus: Record<string, Set<number> | null> = {};
  for (const [k, v] of Object.entries(r.clusterFocus ?? {})) clusterFocus[k] = v ? toSet<number>(v) : null;
  const selectedReadIds: Record<string, Set<string>> = {};
  for (const [k, v] of Object.entries(r.selectedReadIds ?? {})) selectedReadIds[k] = toSet<string>(v);
  const clusterTreeNodes = (r.clusterTreeNodes ?? {}) as Record<string, unknown>;
  const selectedClusters: Record<string, Set<number>> = {};
  for (const [k, v] of Object.entries(r.selectedClusters ?? {})) selectedClusters[k] = toSet<number>(v);
  const selectedDatasets = toArray<string>(r.selectedDatasets).map(mapId);

  // 6. Restore UI state: everything undo knows how to put back (so fields
  // added to snapshots later come back too), then the recovery specifics.
  // Abort before clobbering the browser store if another window replaced the workspace mid-restore (R11-H15).
  if (hasGenerationChanged()) return { problems, generationChanged: true };
  // Highlights, pins and exclusions belong to the workspace being replaced.
  useReadActionsStore.getState().reset();
  // Crash recovery puts back what an undo step leaves alone (the Plots builder: extensions' ``recover``).
  const base = { ...deserializeSavedState(r), ...recoverExtensions(r as unknown as Record<string, unknown>) } as Record<string, unknown>;
  delete base.datasets;  // the backend's list, reconciled above
  delete base.currentGenome;  // set by the genome reload above when it succeeded
  const currentPrimer = useBrowserStore.getState().primer;
  // The saved reference was kept out (--fasta): a saved locus on a contig this reference lacks (chrI under dm6)
  // is not put back; the view stays where it is.
  const now = useBrowserStore.getState();
  const view = keptOut && r.chrom && !findChromInfo(now.chroms, r.chrom)
    ? { chrom: now.chrom, start: now.start, end: now.end } : { chrom: r.chrom, start: r.start, end: r.end };
  useBrowserStore.setState({
    ...base,
    chrom: view.chrom,
    start: view.start,
    end: view.end,
    isReversed: r.isReversed,
    showRelativeCoords: r.showRelativeCoords,
    relativeTSS: r.relativeTSS,
    ...(r.relativeGene !== undefined ? { relativeGene: r.relativeGene } : {}),
    selectedPeaks: toSet<number>(r.selectedPeaks),
    peakModes: r.peakModes as any,
    clusterK: r.clusterK,
    clusterResolution: r.clusterResolution ?? 1,
    clusterMethod: r.clusterMethod,
    // Rules and cluster branches, as undo restores them.
    clusterPeakMode: r.clusterPeakMode ?? 'accessibility',
    clusterFeatureRules: normalizeClusterFeatureRules(r.clusterFeatureRules),
    analysisSortRules: normalizeAnalysisSortRules(r.analysisSortRules),
    analysisFilterRules: normalizeAnalysisFilterRules(r.analysisFilterRules),
    clusterTreeNodes,
    clusterTreeRootIds: r.clusterTreeRootIds ?? [],
    activeClusterTreeNodeId: r.activeClusterTreeNodeId ?? null,
    selectedClusters,
    clusterAssignments,
    clusterOrder,
    clusterLabelSpace: r.clusterLabelSpace ?? {},
    clusterPatterns: r.clusterPatterns,
    clusterCentroids: r.clusterCentroids,
    clusterPeakWidths: r.clusterPeakWidths,
    clusterModelLabelSpace: r.clusterModelLabelSpace ?? null,
    clusterModelSignature: r.clusterModelSignature ?? null,
    clusterModelFitKeys: r.clusterModelFitKeys ?? null,
    clusterMetricCohort: r.clusterMetricCohort ?? {},
    clusterPeakRegions: r.clusterPeakRegions,
    dynamicClustering: r.dynamicClustering,
    dynamicOverlapMode: r.dynamicOverlapMode,
    clusterRefill: r.clusterRefill ?? true,
    clusterRefillMaxDistance: r.clusterRefillMaxDistance ?? 0.5,
    readSortOrder,
    subnucleosomalThreshold: r.subnucleosomalThreshold,
    accessibilityThreshold: r.accessibilityThreshold,
    filteredReadIds,
    readFilterSources: readFilterSources as any,
    clusterFocus,
    readStateDetails: readStateDetails as any,
    transcriptionStateFilters: normalizeTranscriptionStateFilters(r.transcriptionStateFilters),
    // Restore peak rules + peaksByRule (rule-based system)
    ...(r.peakRules ? { peakRules: r.peakRules } : {}),
    ...(r.peaksByRule
      ? { peaksByRule: r.peaksByRule as any }
      : r.customPeaks && (r.customPeaks as any[]).length > 0
        ? { peaksByRule: { 'default-custom': r.customPeaks } as any }
        : {}),
    peaksLocked: r.peaksLocked ?? false,
    selectedGenes: r.selectedGenes as any,
    viewMode: r.viewMode as any,
    sortMode: r.sortMode as any,
    filterMode: r.filterMode as any,
    spanningOnly: r.spanningOnly,
    downsampleCount: r.downsampleCount,
    readDisplayMode: r.readDisplayMode === 'all' ? 'all' : 'sample',
    loadAllReads: r.loadAllReads && typeof r.loadAllReads === 'object' ? { ...r.loadAllReads } : {},
    allReadsDisplayCap: r.allReadsDisplayCap ?? 10_000,
    backgroundReadCap: Object.prototype.hasOwnProperty.call(r, 'backgroundReadCap') ? (r.backgroundReadCap ?? null) : null,
    clusterPreparationCount: r.clusterPreparationCount ?? null,
    clusterPreparationSamples: r.clusterPreparationSamples ?? {},
    analysisSampleCount: r.analysisSampleCount ?? null,
    analysisSampleSeed: r.analysisSampleSeed ?? 'fiberbrowser-analysis',
    enabledModTypes: normalizeLayerToggleMap(r.enabledModTypes as any) ?? {},
    cachedLayerTypes: normalizeLayerToggleMap(r.cachedLayerTypes as any) ?? {},
    clickTargetLayer: r.clickTargetLayer ?? null,
    footprintAnalysisLayer: r.footprintAnalysisLayer ?? null,
    // As history restore does: older autosaves predate these settings.
    legacyLayerInference: r.legacyLayerInference ?? true,
    legacyNucMinSize: r.legacyNucMinSize ?? 90,
    fillSmallGaps: r.fillSmallGaps,
    fillGapSize: r.fillGapSize,
    hideTerminalGaps: r.hideTerminalGaps,
    terminalGapThreshold: r.terminalGapThreshold,
    hideShortEndFootprints: r.hideShortEndFootprints ?? true,
    minFpQuality: r.minFpQuality,
    minFootprints: r.minFootprints,
    minFootprintsAuto: r.minFootprintsAuto ?? false,
    minFootprintsBeforeAllReads: r.minFootprintsBeforeAllReads ?? (r.minFootprints >= 0 ? r.minFootprints : DEFAULT_MIN_FOOTPRINTS),
    minFootprintsRelaxed: normalizeMinFootprintsRelaxed(r.minFootprintsRelaxed),
    minFootprintsAutoRelax: r.minFootprintsAutoRelax !== false,
    // 3.1.4's cutoff and origin flag, as history restores them (merge audit 63 Codex r1 #13)
    minFootprintsAutoRelaxMin: typeof r.minFootprintsAutoRelaxMin === 'number' && r.minFootprintsAutoRelaxMin >= 0 ? r.minFootprintsAutoRelaxMin : 10,
    minFootprintsAutoRelaxed: typeof r.minFootprintsAutoRelaxed === 'boolean' ? r.minFootprints === 0 && r.minFootprintsAutoRelaxed : false,
    showDuplicateReads: r.showDuplicateReads ?? false,
    showQcFailReads: r.showQcFailReads ?? false,
    enabledCigarTypes: r.enabledCigarTypes,
    svDisplayEnabled: r.svDisplayEnabled ?? true,
    svMinLen: r.svMinLen ?? 50,
    svConflictOptions: normalizeSvConflictOptions(r.svConflictOptions),
    svMinSupport: clampMinSvSupport(r.svMinSupport ?? SV_MIN_SUPPORT_DEFAULT),
    svMinVaf: clampMinSvVaf(r.svMinVaf ?? SV_MIN_VAF_DEFAULT),
    darkMode: r.darkMode,
    peakSettings: r.peakSettings,
    activeColormap: migrateColormap(r.activeColormap as any),
    fillReadHeight: r.fillReadHeight,
    showReadTooltip: r.showReadTooltip,
    showCoverageHistogram: r.showCoverageHistogram,
    maxRegionForReads: r.maxRegionForReads ?? 100_000,
    motifThreshold: r.motifThreshold,
    sessionName: r.sessionName,
    uiScale: r.uiScale,
    readRowHeight: r.readRowHeight,
    readScrollOffsets: r.readDisplayMode === 'all' ? r.readScrollOffsets ?? {} : {},
    refreshGeneration: useBrowserStore.getState().refreshGeneration + 1,
    // Keep the saved clusters exactly; re-derive only after navigating away.
    restoredClusterViewport: view.chrom ? { chrom: view.chrom, start: view.start, end: view.end } : null,
    showGenomeOverview: r.showGenomeOverview ?? false,
    publicMode: r.publicMode ?? false,
    fullViewPanelId: r.fullViewPanelId,
    editMode: r.editMode,
    selectedReadIds,
    selectedDatasets: toSet<string>(selectedDatasets),
    selectedFootprints: r.selectedFootprints as any,
    footprintGroups: r.footprintGroups as any,
    footprintCrossHighlight: r.footprintCrossHighlight,
    savedClusters: renameGenomeKeys(hasRemap ? remapSavedClusters((s.savedClusters ?? []) as SavedCluster[], idMap) : (s.savedClusters ?? []), genomeKeys) as any,
    // Regions keep the reference they were made on (the saved one; audit 63 e8): never the server's instead.
    captureRegions: stampReference((r.captureRegions ?? []) as CaptureRegion[],
      { assembly: s.currentGenome ?? null, fasta: s.fastaPath ?? null }) as any,
    capturePadding: r.capturePadding ?? 0,
    hiddenStripPanels: toSet<string>(r.hiddenStripPanels),
    collapsedRows: toSet<number>(r.collapsedRows),
    analysisStripCollapsed: r.analysisStripCollapsed ?? false,
    cooccClusterSelections: r.cooccClusterSelections ?? [],
    // The saved genome, when it (or the saved FASTA, which replaces it) loaded again.
    ...(referenceRestored && r.currentGenome !== undefined ? { currentGenome: r.currentGenome } : {}),
    // Restore primer config
    ...(r.primerConfigBlastDb !== undefined || r.primerSavedPrimers !== undefined
      ? {
          primer: {
            ...currentPrimer,
            targetStart: null,
            targetEnd: null,
            pair: null,
            configFasta: currentPrimer.configFasta ?? null,
            configBlastDb: r.primerConfigBlastDb ?? null,
            designing: false,
            error: null,
            designResults: [],
            savedPrimers: (r.primerSavedPrimers as any[]) ?? [],
            dafcQuads: [],
            mode: currentPrimer.mode ?? 'standard',
            cartTrackDisplay: currentPrimer.cartTrackDisplay ?? 'off',
          },
        }
      : {}),
  } as any);

  // 7. Sync darkMode
  if (s.darkMode) {
    document.documentElement.classList.add('dark');
  } else {
    document.documentElement.classList.remove('dark');
  }
  localStorage.setItem('fiberhmm_darkmode', String(s.darkMode));

  // 8. Sync BLAST DB to localStorage
  if (s.primerConfigBlastDb) {
    localStorage.setItem('fiberhmm_blast_db', s.primerConfigBlastDb);
  }

  // 9. Restore catalog + cart. Backend track indices are process-local, so
  // sources stay metadata-only until a visible cart source or enabled rule
  // needs them.
  if (r.catalog) {
    useBrowserStore.getState().setCatalog(r.catalog);
  }
  if (r.compositeTracks) {
    useBrowserStore.getState().setCompositeTracks(r.compositeTracks);
  }
  if (r.savedTracks) {
    useBrowserStore.getState().setSavedTracks(r.savedTracks);
  }

  // 10. Panels on a reference of their own get its name and chromosomes.
  void usePanelGenomeStore.getState().refresh();

  // 11. Trigger data refetch
  useBrowserStore.getState().triggerRefresh();

  // 12. The Projection map the autosave kept (its datasets under their reopened
  // ids), signed with the restored inputs (after the refresh above moved the counter).
  if (s.readProjection) {
    useBrowserStore.setState({ readProjection: restoreSavedProjection(s.readProjection, idMap, useBrowserStore.getState()) } as any);
  }

  // 12b. The Plots Gallery the autosave kept, its browser states under the reopened dataset ids (its cards keep
  // their own data, panel keys and dataset names); an older save without one leaves the Gallery as it is.
  if (s.plotsGallery && typeof s.plotsGallery === 'object') {
    const gallery = s.plotsGallery as { states?: unknown };
    // Each saved state on its own (remapDatasetIds renames a state's datasets and dataset-keyed records at its top
    // level); the state ids stay.
    const states = gallery.states && typeof gallery.states === 'object' && !Array.isArray(gallery.states)
      ? Object.fromEntries(Object.entries(gallery.states as Record<string, unknown>).map(([id, st]) => [id, remapDatasetIds(st, idMap)]))
      : {};
    restoreGallery({ ...gallery, states });
  }

  // 13. The rest is back; say what isn't.
  if (problems.length > 0) {
    useBrowserStore.getState().setError(`Reopened, except ${problems.join('; ')}.`);
  }
  const generationChanged = hasGenerationChanged();
  // 14. The meta-locus the page was on: its pool is process-local (gone after a restart), so it is reopened from
  // the autosaved spec and working set (its datasets under their reopened ids), as a saved session does. Not
  // awaited: a pool may take a while to build (its progress strip shows it).
  if (!generationChanged) {
    void restoreMetaLocusAfterRecovery(s.metaLocus, r.chrom, idMap);
  }
  return { problems, generationChanged };
}

/** A saved meta-locus with its datasets, and the dataset of each added read (``[dataset id, read name, site index]``),
 *  under their reopened ids. */
function recoveredMetaPayload(saved: unknown, idMap: Record<string, string>): Partial<MetaLocusSession> | null {
  const raw = saved && typeof saved === 'object' ? saved as Partial<MetaLocusSession> : null;
  if (!raw) return null;
  return { ...raw, ...(raw.dataset_ids ? { dataset_ids: raw.dataset_ids.map(id => remapId(id, idMap)) } : {}),
    ...(Array.isArray(raw.extra_entries) ? { extra_entries: raw.extra_entries.map(entry => (Array.isArray(entry) && typeof entry[0] === 'string'
      ? [remapId(entry[0], idMap), ...entry.slice(1)] as typeof entry : entry)) } : {}) };
}

export { renameMetaChroms };

/**
 * Reopen a recovered page's meta-locus pool (``saved``: the autosave's metaLocus payload). When the page was on the
 * meta contig but its pool cannot come back (an older autosave without the payload, a moved BED, a failed build),
 * the view falls back to the last real locus with a message instead of an empty contig.
 */
export function restoreMetaLocusAfterRecovery(saved: unknown, chrom: string | null | undefined, idMap: Record<string, string>): Promise<void> {
  const onMeta = isMetaChrom(chrom);
  const raw = saved && typeof saved === 'object' ? saved as Partial<MetaLocusSession> : null;
  const fallBack = (reason: string) => {
    if (!isMetaChrom(useBrowserStore.getState().chrom)) return;
    const real = raw?.lastRealLocus ?? useMetaLocusStore.getState().lastRealLocus;
    if (real) useBrowserStore.getState().setViewport(real.chrom, real.start, real.end);
    useBrowserStore.getState().setError(`The meta-locus could not be reopened (${reason})${real ? '; showing the last real locus' : ''}.`);
  };
  if (!raw?.bed_path) {
    if (onMeta) fallBack('its pool was not saved: open it again from its BED');
    return Promise.resolve();
  }
  return restoreMetaLocusSession(recoveredMetaPayload(raw, idMap), onMeta).then(() => {
    const { error } = useMetaLocusStore.getState();
    if (error) fallBack(error);
  }, error => fallBack(error instanceof Error ? error.message : String(error)));
}

/**
 * The restored page is where its history starts: Undo then never goes back to
 * the page as it was before the restore (the empty launch view). Effects that
 * echo the restore (the view moved to the saved locus) are not steps either.
 */
export function startHistoryAtRestoredState(label: string): void {
  const store = useBrowserStore.getState();
  store.clearHistory();
  store.pushSnapshot(label, { kind: 'session' });
  useBrowserStore.setState({ _lastRestoreTime: Date.now() } as any);
}

type DerivedLayerMeta = { kind?: string; consensus_job_id?: string | null; bundle_path?: string | null; bundle_paths?: string[] | null };

/**
 * Attach again the derived layers saved datasets had: `.fiberlayers` bundles
 * are loaded from their files; a footprint-class run is shown again when this
 * server still has it (runs are kept in memory, not across a restart: then
 * it's reported). Layers already on the dataset are left alone.
 */
export async function restoreSavedDerivedLayers(
  saved: SerializedDataset[],
  idMap: Record<string, string>,
  problems: string[],
): Promise<void> {
  const store = useBrowserStore;
  const layersOf = (id: string) => Object.values(
    ((store.getState().datasets as Array<{ id: string; derived_layers?: Record<string, DerivedLayerMeta> }>).find(d => d.id === id)?.derived_layers) ?? {},
  );
  const jobs = new Map<string, string[]>();
  let changed = false;
  for (const dataset of saved) {
    const id = idMap[dataset.id];
    if (!id) continue;
    const { consensusJobs, bundles } = derivedLayerSources(dataset);
    const current = layersOf(id);
    const attached = new Set(current.flatMap(m => m?.bundle_paths ?? [m?.bundle_path]));
    for (const path of bundles) {
      if (attached.has(path)) continue;
      try {
        const res = await loadDerivedLayers(path, [id]);
        if (res.success) changed = true;
        else problems.push(`${dataset.label}'s layers from ${path} (${res.error ?? 'not attached'})`);
      } catch (e) {
        problems.push(`${dataset.label}'s layers from ${path} (${e instanceof Error ? e.message : String(e)})`);
      }
    }
    for (const job of consensusJobs) {
      if (current.some(m => m?.kind === 'consensus-workflow' && m.consensus_job_id === job)) continue;
      // A run is bound to the dataset ids it ran on: one that came back under
      // another id can't take it (rerun Find classes, or open a saved session file).
      if (id !== dataset.id) {
        problems.push(`the footprint classes of ${dataset.label} (its run was for the dataset as first opened: run Find classes again)`);
        continue;
      }
      jobs.set(job, [...(jobs.get(job) ?? []), dataset.label]);
    }
  }
  if (jobs.size > 0) {
    let available = new Set<string>();
    try {
      available = new Set((await getConsensusJobs()).jobs.filter(j => j.status === 'complete').map(j => j.job_id));
    } catch { /* an older server: reported below */ }
    for (const [job, labels] of jobs) {
      if (!available.has(job)) {
        problems.push(`the footprint classes of ${labels.join(', ')} (that run ended with the previous launch: run Find classes again, or save sessions to a file to keep their runs)`);
        continue;
      }
      try {
        await activateConsensus(job);
        changed = true;
      } catch (e) {
        problems.push(`the footprint classes of ${labels.join(', ')} (${e instanceof Error ? e.message : String(e)})`);
      }
    }
  }
  if (!changed) return;
  try {
    const response = await getDatasets();
    const state = store.getState();
    state.setDatasets(state.datasets.map(d => {
      const server = response.datasets.find((v: { id: string }) => v.id === d.id);
      return server ? { ...d, available_layers: server.available_layers, derived_layers: server.derived_layers } : d;
    }));
  } catch { /* the layer list catches up on the next dataset refresh */ }
}

/** Whether the reference a dataset has now is the one it was saved with. */
export function referenceMatchesSaved(info: PanelGenomeInfo | undefined, source: NonNullable<SerializedDataset['reference']>['source']): boolean {
  if (!info) return false;
  if (source.genome_id) return info.kind === 'registry' && (info.genome_id ?? info.key) === source.genome_id;
  if (source.fasta_path) {
    return info.kind === 'fasta' && !!info.fasta_path && normPath(info.fasta_path) === normPath(source.fasta_path)
      && (!source.gtf_path || (!!info.gtf_path && normPath(info.gtf_path) === normPath(source.gtf_path)));
  }
  if (source.contigs) return info.kind === 'contigs' || info.kind === 'header_fasta';
  return false;
}

/**
 * Attach again the reference each saved dataset had of its own (a registry
 * genome, a FASTA, its contigs), unless the server still has it on that
 * dataset. Returns old key -> new key for the panels that showed it.
 */
export async function restoreDatasetReferences(
  saved: SerializedDataset[],
  idMap: Record<string, string>,
  problems: string[] = [],
): Promise<Record<string, string>> {
  const withReference = saved.filter(d => d.reference && idMap[d.id]);
  if (withReference.length === 0) return {};
  let assigned: Record<string, string> = {};
  let genomes: PanelGenomeInfo[] = [];
  try {
    const current = await getPanelGenomes();
    assigned = current.datasets ?? {};
    genomes = current.genomes ?? [];
  } catch { /* an older server: try to attach */ }
  const keys: Record<string, string> = {};
  for (const dataset of withReference) {
    const reference = dataset.reference!;
    const id = idMap[dataset.id];
    // Kept only when it is the saved reference (the dataset may have been put
    // on another one since): otherwise its saved loci would be read on the wrong assembly.
    if (assigned[id] && referenceMatchesSaved(genomes.find(g => g.key === assigned[id]), reference.source)) {
      keys[reference.key] = assigned[id];
      continue;
    }
    try {
      const res = await attachPanelGenome({ dataset_ids: [id], ...reference.source });
      if (res.success && res.genome?.key) keys[reference.key] = res.genome.key;
      // Its reference is the main genome now: the dataset follows it (nothing to rename).
      else if (res.success && res.main) continue;
      else if (!res.success) {
        console.warn(`Restore: ${dataset.label}'s reference ${reference.key}: ${res.error ?? 'not loaded'}`);
        problems.push(`${dataset.label}'s reference ${reference.key} (${res.error ?? 'not loaded'})`);
      }
    } catch (e) {
      console.warn(`Restore: ${dataset.label}'s reference ${reference.key}`, e);
      problems.push(`${dataset.label}'s reference ${reference.key} (${e instanceof Error ? e.message : String(e)})`);
    }
  }
  return keys;
}

/**
 * References whose key changed on reattaching them: every `genome` field of the
 * snapshot (panels, saved peaks, …) follows the new key.
 */
export function renameGenomeKeys<T>(value: T, keys: Record<string, string>): T {
  if (!Object.keys(keys).some(k => keys[k] !== k)) return value;
  const walk = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.map(walk);
    if (!v || typeof v !== 'object') return v;
    const out: Record<string, unknown> = {};
    for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
      out[k] = k === 'genome' && typeof x === 'string' && Object.prototype.hasOwnProperty.call(keys, x) ? keys[x] : walk(x);
    }
    return out;
  };
  return walk(value) as T;
}

/** Only offer to restore when there is analysis worth getting back. */
export function autoSaveHasWork(state: SerializedState): boolean {
  const nonEmpty = (value: unknown): boolean => {
    if (Array.isArray(value)) return value.length > 0;
    if (value && typeof value === 'object') return Object.values(value as object).some(nonEmpty);
    return value != null && value !== false && value !== '';
  };
  const s = state as unknown as Record<string, unknown>;
  // Scanned peaks alone are not work (auto-scan fills them on every load);
  // a peak selection is.
  if (['clusterAssignments', 'selectedPeaks', 'footprintGroups', 'filteredReadIds', 'excludedReadIds', 'readSortOrder',
    'captureRegions', 'selectedGenes', 'catalog', 'savedTracks', 'primerSavedPrimers'].some(key => nonEmpty(s[key]))) return true;
  const composites = Array.isArray(s.compositeTracks) ? s.compositeTracks as Array<{ id?: string }> : [];
  if (composites.some(track => track.id !== '__default_metaprofile__')) return true;
  // Plots: a kept (or imported) Gallery card, or a builder changed from its defaults. Neither makes a history step.
  const gallery = s.plotsGallery as { entries?: Array<{ status?: string }> } | undefined;
  if (Array.isArray(gallery?.entries) && gallery!.entries.some(e => e && e.status !== 'working')) return true;
  return plotsBuilderChanged(s.plotsWorkspace);
}

/** The autosaved Plots builder differs from a new one (its plot's id aside). */
function plotsBuilderChanged(saved: unknown): boolean {
  if (!saved || typeof saved !== 'object') return false;
  const comparable = (ws: PlotsWorkspaceState) => JSON.stringify({ ...ws, current: { ...ws.current, id: '' } });
  return comparable(normalizePlotsWorkspace(saved)) !== comparable(emptyPlotsWorkspace());
}

/** Whether a durable server recovery summary represents protectable work (datasets or dataset-free analysis). */
export function recoverySummaryHasWork(summary: CheckpointSummary | null | undefined): boolean {
  if (!summary) return false;
  if (summary.has_work === true) return true;
  if (Boolean(summary.has_reference)) return true;
  if (Number(summary.dataset_count ?? 0) > 0) return true;
  if (Number(summary.panel_count ?? 0) > 0) return true;
  if (Number(summary.plot_count ?? 0) > 0) return true;
  if (Number(summary.cluster_fit_count ?? 0) > 0) return true;
  if (Number(summary.cluster_count ?? 0) > 0) return true;
  if (Number(summary.catalog_count ?? 0) > 0) return true;
  if (Number(summary.saved_tracks_count ?? 0) > 0) return true;
  if (Number(summary.capture_region_count ?? 0) > 0) return true;
  if (Number(summary.selected_features_count ?? 0) > 0) return true;
  if (Number(summary.selected_peaks_count ?? 0) > 0) return true;
  if (Number(summary.pinned_reads_count ?? 0) > 0) return true;
  if (Number(summary.hub_anchors_count ?? 0) > 0) return true;
  if (Number(summary.hub_scans_count ?? 0) > 0) return true;
  if (Number(summary.hub_pinned_count ?? 0) > 0) return true;
  if (Number(summary.excluded_reads_count ?? 0) > 0) return true;
  if (Number(summary.filtered_panel_count ?? 0) > 0) return true;
  if (Boolean(summary.has_external_files)) return true;
  return false;
}

/**
 * Apply the same launch-classification model as IndexedDB autosave to durable server-side
 * crash recovery: clean restarts respect user preference & Welcome, same-boot reloads never
 * masquerade as a prior crash, and crashed earlier runs offer amber crash recovery.
 */
export function decideServerRecoveryOffer(
  status: CheckpointRecoveryStatus | null,
  launch: LaunchInfo | null,
  options: {
    preference?: LastSessionPreference;
    otherTabLive?: boolean;
  } = {},
): LaunchOffer {
  const rec = status?.success ? status.recovery : null;
  if (!rec) return null;
  if (!recoverySummaryHasWork(rec.summary)) return null;
  const effectiveLaunch: LaunchInfo | null = launch ?? (status?.launch ? {
    boot_id: status.launch.boot_id,
    previous_exit: status.launch.previous_exit as PreviousExit,
    previous_boot_id: status.launch.previous_boot_id,
    started: status.launch.started,
  } : null);
  const recBootId = rec.boot_id ?? null;
  const currentBootId = effectiveLaunch?.boot_id ?? null;
  // A recovery written during THIS live server run is not an interrupted prior run
  // (even if the run before this one had crashed).
  if (recBootId && currentBootId && recBootId === currentBootId) {
    return null;
  }
  const fromEarlierRun = Boolean(recBootId && currentBootId && recBootId !== currentBootId);
  if (!fromEarlierRun && options.otherTabLive) {
    return null;
  }
  const prevBootId = effectiveLaunch?.previous_boot_id ?? null;
  // Clean exit describes ONLY the immediately preceding server boot (`previous_boot_id`).
  // An older crash snapshot from an earlier boot (before a subsequent empty clean run)
  // MUST NOT be downgraded to a clean reopen or discarded under a "fresh" preference.
  const matchesPreviousBoot = !prevBootId || (recBootId !== null && recBootId === prevBootId);
  if (fromEarlierRun && effectiveLaunch?.previous_exit === 'clean' && matchesPreviousBoot) {
    const preference = options.preference ?? 'ask';
    if (preference === 'fresh') return 'discard';
    return preference === 'reopen' ? 'auto-reopen' : 'reopen';
  }
  return 'recover';
}

/** The longest the Welcome card waits for the launch offer to be decided (ms). */
const DECIDING_WELCOME_MS = 3_000;
/** Brief bound on waiting for startup CLI dataset list so a hung /api/datasets never stalls recovery offers. */
const STARTUP_IDS_WAIT_MS = 250;
const RECOVERY_STATUS_RETRY_MS = [5_000, 15_000, 30_000] as const;

export function CrashRecoveryBanner() {
  const [autoSave, setAutoSave] = useState<AutoSaveEntry | null>(null);
  const [offer, setOffer] = useState<LaunchOffer>(null);
  const [dismissed, setDismissed] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [serverRecovery, setServerRecovery] = useState<CheckpointRecoveryStatus | null>(null);
  const [serverOffer, setServerOffer] = useState<LaunchOffer>(null);
  const [serverRecoveryDismissed, setServerRecoveryDismissed] = useState(false);
  const savedCheckpointCount = useCheckpointStore(s => s.checkpoints.length);
  // The offer stays until it's used or dismissed, or a new dataset is loaded
  // (then this is a different session). Datasets the server already had when
  // the page opened (CLI launches) don't count.
  const [startupDatasetIds, setStartupDatasetIds] = useState<Set<string> | null>(null);
  const launchRestoreCompletedRef = useRef(false);
  const retireLaunchArbitrationRef = useRef<(() => void) | null>(null);
  const datasetIds = useBrowserStore(s => s.datasets.map(d => d.id).join('\n'));
  // Datasets a restore opens are not a new session.
  const sessionStarted = !restoring && startupDatasetIds !== null
    && datasetIds.split('\n').some(id => id && !startupDatasetIds.has(id));
  // Once started, removing that dataset again doesn't bring the offer back.
  useEffect(() => {
    if (!sessionStarted) return;
    // Another session started instead of reopening the last one (Start fresh): it replaces the saved one. Crash
    // recovery keeps its save until there is work to replace it with.
    if (offer === 'reopen' || serverOffer === 'reopen') supersedeLastSession();
    setDismissed(true);
    setServerRecoveryDismissed(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionStarted]);

  /** The datasets open now count as this session's (a restore opened them). */
  const adoptOpenDatasets = () => setStartupDatasetIds(new Set(useBrowserStore.getState().datasets.map(d => d.id)));

  /**
   * Restore a saved session. The autosave holds the saved copy until the
   * restore is complete and saved again (a half-restored page never replaces
   * it); a failed restore keeps the offer to try again.
   */
  const runRestore = async (
    entry: AutoSaveEntry,
    kind: LaunchOffer,
    opts?: { expectedGeneration?: number | null },
  ): Promise<boolean> => {
    // R11-H15: Validate saved recovery identity, route matching durable server recovery through
    // transactional server staging, protect any populated workspace with an automatic safety
    // checkpoint first, and fail closed without overwriting autosave if ANY reconstruction error
    // or concurrent workspace replacement occurred during fallback recovery!
    const validOptionalString = (v: unknown) => v === undefined || v === null || (typeof v === 'string' && v.trim().length > 0);
    const validOptionalGen = (v: unknown) =>
      v === undefined || v === null || (typeof v === 'number' && Number.isInteger(v) && v >= 0);
    if (
      !entry
      || !entry.state
      || typeof entry.state !== 'object'
      || typeof entry.timestamp !== 'number'
      || !Number.isFinite(entry.timestamp)
      || !validOptionalString(entry.projectId)
      || !validOptionalString(entry.activeCheckpointId)
      || !validOptionalGen(entry.workspaceGeneration)
    ) {
      useBrowserStore.getState().setError('Saved crash recovery snapshot has invalid identity metadata and could not be restored.');
      return false;
    }
    const { workspaceHasProtectableWork } = await import('../../features/checkpoints/summary');
    if (kind === 'auto-reopen' && workspaceHasProtectableWork(useBrowserStore.getState())) {
      return false;
    }
    // Route applicable IndexedDB recovery carrying projectId through transactional server staging
    // whenever the server holds a matching durable recovery snapshot for that project that is at
    // least as fresh (so we never downgrade to piecemeal restoration or drop newer local edits).
    if (entry.projectId) {
      let matchedStatus: CheckpointRecoveryStatus | null = null;
      if (serverRecovery?.project_id === entry.projectId && serverRecovery.recovery) {
        matchedStatus = serverRecovery;
      } else {
        try {
          const queried = await getRecoveryStatus();
          if (queried?.recovery && queried.project_id === entry.projectId) {
            matchedStatus = queried;
          }
        } catch {
          // Older server or offline: fall through to guarded fallback below.
        }
      }
      if (matchedStatus?.recovery) {
        const srvTs = Date.parse(matchedStatus.recovery.updated_at);
        const sameGenRecent = typeof entry.workspaceGeneration === 'number'
          && matchedStatus.recovery.workspace_generation === entry.workspaceGeneration
          && !Number.isNaN(srvTs)
          && srvTs >= entry.timestamp - 60_000;
        const srvAtLeastAsFresh = !Number.isNaN(srvTs) && srvTs >= entry.timestamp - 2_000;
        if (srvAtLeastAsFresh || sameGenRecent) {
          return runServerRestore(matchedStatus, kind);
        }
      }
    }
    const { guardDestructiveActionWithContext, needsSafetyBackup } = await import('../../features/checkpoints/autoCheckpoint');
    const { releaseProtectionToken } = await import('../../api/checkpoints');
    let fallbackProtToken: string | null = null;
    let fallbackProjId: string | null = null;
    let fallbackGen: number | null = opts?.expectedGeneration ?? getWorkspaceGeneration();
    if (needsSafetyBackup(useBrowserStore.getState(), useCheckpointStore.getState())) {
      const guard = await guardDestructiveActionWithContext({
        reason: 'before_session_replace',
        name: 'Before restoring crash recovery',
        actionLabel: 'restore saved crash recovery',
      });
      if (!guard.proceed) return false;
      fallbackProtToken = guard.protectionToken;
      fallbackProjId = guard.projectId;
      fallbackGen = guard.workspaceGeneration ?? fallbackGen;
    }
    setRestoring(true);
    setLaunchUi({ restoring: true });
    setLaunchOfferPending(true);

    // R12-H13 + R13-H11..H13 + R14-H08 + R14-H09 + R14-H10:
    // - Use the canonical server session schema (`reference.genome`, `panel_genomes.contexts`,
    //   `derived_layers` declarations).
    // - Refuse unrepresentable exact state (live-lift, restricted read_pool without pool payload,
    //   missing dataset paths, derived layers missing bundle paths) cleanly WITHOUT touching live state.
    // - NEVER fall back to piecemeal /api/datasets/add on transport error, 404/405/501, or indeterminate
    //   responses lacking workspace_generation; reconcile against server generation and fail closed!
    // - Enforce server-side `require_empty_workspace: true` on automatic launch reopen (`kind === 'auto-reopen'`)!
    // - Verify reconstructed registry reference sequence identity (has_fasta + current_genome) before succeeding!
    // - Route successful transactional responses through runCoordinatedWork(targetGen) so delayed
    //   superseded imports NEVER overwrite newer frontend state or replace the recovery entry!
    const tryTransactionalIdbImport = async (): Promise<void> => {
      const st = withoutMissingPackState(entry.state);
      const savedDatasets = Array.isArray(st.datasets) ? st.datasets : [];
      if (savedDatasets.some(d => Boolean(d.live_lift))) {
        throw new Error('This saved snapshot contains live-lift datasets that cannot be reconstructed transactionally from browser storage alone.');
      }
      if (savedDatasets.some(d => Boolean((d as { read_pool?: unknown }).read_pool))) {
        throw new Error('This saved snapshot contains restricted cluster pop-out datasets whose molecule membership requires a server-side checkpoint or recovery snapshot.');
      }
      // R15-H09: Explicitly refuse Phase 3 meta-locus state in browser crash recovery rather than silently degrading!
      const rawMetaLocus = (st as { metaLocus?: unknown }).metaLocus;
      if (rawMetaLocus && typeof rawMetaLocus === 'object') {
        throw new Error('This saved snapshot contains an active meta-locus view, which is not yet supported for exact crash recovery.');
      }
      // R15-H08: Explicitly refuse snapshots captured mid-refill rather than silently losing refill results!
      if ((st as { incompleteRefillPending?: boolean }).incompleteRefillPending) {
        throw new Error('This saved snapshot had an incomplete cluster refill and cannot be reconstructed exactly.');
      }
      const hasPaths = savedDatasets.every(d => Array.isArray(d.paths) && d.paths.length > 0);
      if (!hasPaths) {
        throw new Error('This saved snapshot is missing dataset file paths required for transactional crash recovery.');
      }
      const panelGenomes: Record<string, unknown> = {};
      const pgAssignments: Record<string, string> = {};
      const pgContexts: Record<string, unknown> = {};
      for (const ds of savedDatasets) {
        if (ds.reference?.key && ds.reference.source) {
          pgAssignments[ds.id] = ds.reference.key;
          pgContexts[ds.reference.key] = ds.reference.source;
        }
      }
      if (Object.keys(pgAssignments).length > 0) {
        panelGenomes.datasets = pgAssignments;
        panelGenomes.contexts = pgContexts;
      }
      const refBlock: Record<string, unknown> = {};
      if (st.currentGenome) refBlock.genome = st.currentGenome;
      if (st.fastaPath) refBlock.fasta_path = st.fastaPath;
      if (typeof st.referenceSequenceDigest === 'string' && st.referenceSequenceDigest.trim()) {
        refBlock.sequence_digest = st.referenceSequenceDigest.trim();
      }
      if (Array.isArray(st.referencePairs) && st.referencePairs.length > 0) {
        refBlock.pairs = st.referencePairs;
      }
      if (Array.isArray(st.genomeDeclarations) && st.genomeDeclarations.length > 0) {
        refBlock.genome_declarations = st.genomeDeclarations;
      }
      const serializedDatasets = savedDatasets.map(ds => {
        const rawDerived = (ds as { derived_layers?: Record<string, unknown> }).derived_layers;
        let derivedOut: Record<string, unknown> | undefined;
        if (rawDerived && typeof rawDerived === 'object' && Object.keys(rawDerived).length > 0) {
          for (const [layerKey, layerVal] of Object.entries(rawDerived)) {
            const lv = layerVal as { bundle_path?: unknown; bundle_paths?: unknown } | null;
            const hasBundle = Boolean(
              (typeof lv?.bundle_path === 'string' && lv.bundle_path.trim())
              || (Array.isArray(lv?.bundle_paths) && lv.bundle_paths.some(p => typeof p === 'string' && p.trim())),
            );
            if (!hasBundle) {
              throw new Error(`Dataset "${ds.label || ds.id}" has derived layer "${layerKey}" without a portable bundle path; refusing incomplete crash recovery.`);
            }
          }
          derivedOut = rawDerived;
        }
        return {
          id: ds.id,
          label: ds.label,
          paths: ds.paths,
          color: ds.color,
          data_type: ds.data_type ?? 'bam',
          ...(ds.molecule_groups ? { molecule_groups: ds.molecule_groups } : {}),
          ...(ds.joint_dedup ? { joint_dedup: ds.joint_dedup } : {}),
          ...(derivedOut ? { derived_layers: derivedOut } : {}),
        };
      });
      const sessionPayload: Record<string, unknown> = {
        version: '2.0',
        viewport: {
          chrom: st.chrom ?? null,
          start: typeof st.start === 'number' ? st.start : 0,
          end: typeof st.end === 'number' ? st.end : 0,
        },
        datasets: serializedDatasets,
        overlays: [],
        orthogonal_tracks: [],
        ...(Object.keys(refBlock).length > 0 ? { reference: refBlock } : {}),
        ...(Object.keys(panelGenomes).length > 0 ? { panel_genomes: panelGenomes } : {}),
        frontend: st as unknown as Record<string, unknown>,
      };
      const { fetchApiResponse } = await import('../../api/sharedFetch');
      const { workspaceGenerationHeaders } = await import('../../features/checkpoints/workspaceGeneration');
      const { hydrateServerImportResult } = await import('../../api/session');
      const { runCoordinatedWork } = await import('../../features/checkpoints/hydrationCoordinator');
      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
        ...workspaceGenerationHeaders(),
      };
      if (fallbackGen !== null) headers['X-FiberBrowser-Workspace-Generation'] = String(fallbackGen);
      if (fallbackProjId) headers['X-FiberBrowser-Project-Id'] = fallbackProjId;
      if (fallbackProtToken) headers['X-FiberBrowser-Protection-Token'] = fallbackProtToken;
      let resp: Response;
      try {
        resp = await fetchApiResponse('/api/session/import', {
          method: 'POST',
          headers,
          body: JSON.stringify({
            session: sessionPayload,
            import_checkpoints: false,
            strict_exact_eligibility: true,
            strict_reference_identity: true,
            ...(kind === 'auto-reopen' ? { require_empty_workspace: true } : {}),
            ...(fallbackGen !== null ? { expected_generation: fallbackGen } : {}),
            ...(fallbackProjId ? { expected_project_id: fallbackProjId } : {}),
            ...(fallbackProtToken ? { protection_token: fallbackProtToken } : {}),
          }),
        });
      } catch (transportErr) {
        // NEVER fall back to piecemeal /api/datasets/add on transport error (R13-H11)!
        try {
          const revResp = await fetchApiResponse('/api/workspace/revision');
          if (revResp.ok) {
            const revData = (await revResp.json()) as { workspace_generation?: unknown };
            if (typeof revData?.workspace_generation === 'number' && fallbackGen !== null && revData.workspace_generation > fallbackGen) {
              throw new Error('Connection dropped after the server workspace changed; reload or refresh before retrying recovery so no newer work is overwritten.');
            }
          }
        } catch (reconcileErr) {
          if (reconcileErr instanceof Error && reconcileErr.message.includes('server workspace changed')) {
            throw reconcileErr;
          }
        }
        throw new Error(
          `Connection lost during transactional crash recovery (${transportErr instanceof Error ? transportErr.message : String(transportErr)}); no partial datasets were applied.`,
        );
      }
      if (resp.status === 404 || resp.status === 405 || resp.status === 501) {
        // R14-H08: NEVER fall back to piecemeal /api/datasets/add when atomic import is unavailable!
        throw new Error(`Transactional crash recovery is unavailable on this server (HTTP ${resp.status}); refusing partial reconstruction.`);
      }
      let data: Record<string, unknown> | null = null;
      try {
        data = (await resp.json()) as Record<string, unknown>;
      } catch {
        data = null;
      }
      if (!resp.ok || !data || data.success === false || data.activated === false) {
        const errMsg = String(data?.message || data?.error || data?.detail || `HTTP ${resp.status}`);
        throw new Error(errMsg);
      }
      // R14-H08: An indeterminate 200 response lacking workspace_generation MUST NOT trigger incremental
      // reconstruction — reconcile against server revision and fail closed preserving the IndexedDB snapshot!
      if (typeof data.workspace_generation !== 'number') {
        try {
          const revResp = await fetchApiResponse('/api/workspace/revision');
          if (revResp.ok) {
            const revData = (await revResp.json()) as { workspace_generation?: unknown };
            if (typeof revData?.workspace_generation === 'number' && fallbackGen !== null && revData.workspace_generation > fallbackGen) {
              throw new Error('Server workspace generation advanced during an indeterminate recovery response; refresh before retrying.');
            }
          }
        } catch (reconcileErr) {
          if (reconcileErr instanceof Error && reconcileErr.message.includes('Server workspace generation advanced')) {
            throw reconcileErr;
          }
        }
        throw new Error('Transactional crash recovery returned an indeterminate response without workspace_generation; refusing partial reconstruction.');
      }
      const targetGen = data.workspace_generation;
      const obsBeforeHydrate = getObservedWorkspaceGeneration();
      const appliedBeforeHydrate = getWorkspaceGeneration();
      if (
        (typeof obsBeforeHydrate === 'number' && targetGen < obsBeforeHydrate)
        || (typeof appliedBeforeHydrate === 'number' && targetGen <= appliedBeforeHydrate)
      ) {
        throw new Error('Crash recovery was superseded by a newer workspace change; keeping newer workspace state.');
      }
      const expectedGenome = typeof st.currentGenome === 'string' && st.currentGenome.trim() ? st.currentGenome.trim() : null;
      const coord = await runCoordinatedWork<Record<string, unknown>, Record<string, unknown>>(
        targetGen,
        async () => data!,
        async p => {
          const hydrated = await hydrateServerImportResult(p, {
            checkpointMode: true,
            historyBaselineLabel: kind === 'recover' ? 'Restored session' : 'Reopened last session',
          });
          const rejectedRefills = (hydrated as { _rejectedRefills?: Record<string, string> })._rejectedRefills;
          const malformedFields = (hydrated as { _malformedFields?: string[] })._malformedFields;
          const resObj = (hydrated.results ?? {}) as { contact_map_error?: string; consensus_runs_failed?: unknown[]; fasta_error?: string };
          const cmErr = resObj.contact_map_error;
          const fastaErr = resObj.fasta_error;
          const failedConsensus = Array.isArray(resObj.consensus_runs_failed) ? resObj.consensus_runs_failed : [];
          // R14-H10, R15-H07, R16-H07: Verify saved reference sequence AND full-content digest across
          // registry genomes, local FASTAs, and reference collections!
          const expectedDigest = typeof st.referenceSequenceDigest === 'string' && st.referenceSequenceDigest.trim()
            ? st.referenceSequenceDigest.trim()
            : null;
          const actualDigest = (
            (hydrated as { reference_sequence_digest?: string | null }).reference_sequence_digest
            ?? ((hydrated as { reference?: { sequence_digest?: string | null } }).reference?.sequence_digest ?? null)
          );
          const digestMismatch = Boolean(expectedDigest && (!actualDigest || actualDigest !== expectedDigest));
          const missingSavedRefSeq = Boolean(
            digestMismatch
            || (
              expectedGenome
              && (
                !(hydrated.has_fasta || hydrated.fasta_loaded || useBrowserStore.getState().hasFasta)
                || (hydrated.current_genome !== expectedGenome && useBrowserStore.getState().currentGenome !== expectedGenome)
              )
            ),
          );
          // R15-H08: Verify EVERY saved completed cluster refill key was reconstructed with matching membership!
          const expectedSavedRefills = (st.savedClusterRefills && typeof st.savedClusterRefills === 'object')
            ? (st.savedClusterRefills as Record<string, {
                workingReadIds?: string[];
                addedAssignments?: Record<string, number>;
                total?: number;
                added?: number;
              }>)
            : null;
          const missingSavedRefills: string[] = [];
          if (expectedSavedRefills) {
            const liveStore = useBrowserStore.getState();
            const liveRefillInfo = liveStore.clusterRefillInfo ?? {};
            const liveClusterAssignments = liveStore.clusterAssignments ?? {};
            for (const [rKey, expectedRf] of Object.entries(expectedSavedRefills)) {
              const restoredRf = liveRefillInfo[rKey];
              if (!restoredRf) {
                missingSavedRefills.push(rKey);
                continue;
              }
              const liveAssign = restoredRf.written ?? liveClusterAssignments[rKey] ?? {};
              if (
                (typeof expectedRf?.total === 'number' && restoredRf.total !== expectedRf.total)
                || (typeof expectedRf?.added === 'number' && restoredRf.added !== expectedRf.added)
              ) {
                missingSavedRefills.push(rKey);
                continue;
              }
              if (expectedRf?.addedAssignments && typeof expectedRf.addedAssignments === 'object') {
                const addedMismatch = Object.entries(expectedRf.addedAssignments).some(
                  ([rid, lbl]) => liveAssign[rid] !== lbl,
                );
                if (addedMismatch) {
                  missingSavedRefills.push(rKey);
                  continue;
                }
              }
              if (Array.isArray(expectedRf?.workingReadIds)) {
                const missingRead = expectedRf.workingReadIds.some(
                  rid => !(rid in liveAssign),
                );
                if (missingRead) {
                  missingSavedRefills.push(rKey);
                }
              }
            }
          }
          const hasProblem = Boolean(
            (rejectedRefills && Object.keys(rejectedRefills).length > 0)
            || missingSavedRefills.length > 0
            || (malformedFields && malformedFields.length > 0)
            || cmErr
            || fastaErr
            || hydrated.incomplete_consensus_runs
            || failedConsensus.length > 0
            || missingSavedRefSeq,
          );
          return {
            result: hydrated,
            verification: {
              verified: !hasProblem,
              ...(missingSavedRefSeq
                ? { error: `Saved reference genome "${expectedGenome}" was not reconstructed with matching sequence data.` }
                : missingSavedRefills.length > 0
                  ? { error: `Saved cluster refill results were not fully restored for: ${missingSavedRefills.join(', ')}.` }
                  : {}),
            },
          };
        },
        { verified: false },
        { mode: 'session_import' },
      );
      const obsAfter = getObservedWorkspaceGeneration();
      if (coord.skippedStale || (typeof obsAfter === 'number' && targetGen < obsAfter)) {
        throw new Error('Crash recovery was superseded by a newer workspace change; keeping newer workspace state.');
      }
      if (!coord.verification?.verified) {
        const resObj = ((coord.result?.results ?? {}) as { contact_map_error?: string; fasta_error?: string });
        const vErr = (coord.verification as { error?: string } | undefined)?.error;
        throw new Error(vErr || resObj.fasta_error || resObj.contact_map_error || 'Crash recovery state could not be fully verified.');
      }
    };

    try {
      await tryTransactionalIdbImport();
    } catch (e) {
      if (fallbackProtToken) void releaseProtectionToken(fallbackProtToken, fallbackProjId);
      console.error('Crash recovery failed:', e);
      adoptOpenDatasets();
      setRestoring(false);
      setLaunchUi({ restoring: false });
      setLaunchOfferPending(true);
      const what = kind === 'recover' ? 'restore the session' : 'reopen your last session';
      useBrowserStore.getState().setError(`Could not ${what}: ${e instanceof Error ? e.message : String(e)}. Try ${kind === 'recover' ? 'Restore' : 'Reopen'} again.`);
      return false;
    }
    if (fallbackProtToken) void releaseProtectionToken(fallbackProtToken, fallbackProjId);
    markRestoredWork();
    adoptOpenDatasets();
    launchRestoreCompletedRef.current = true;
    retireLaunchArbitrationRef.current?.();
    setOffer(null);
    setDismissed(true);
    // Hide any redundant server recovery offer without destroying its on-disk snapshot until
    // the restored session produces a new verified save.
    setServerOffer(null);
    setServerRecoveryDismissed(true);
    useCheckpointStore.getState().setServerRecoveryOfferActive(false);
    setRestoring(false);
    setLaunchUi({ restoring: false });
    // Saved again as restored (under this run), then the autosave goes on.
    try {
      const { autoSaveNow } = await import('../../hooks/useAutoSave');
      await autoSaveNow();
    } catch { /* the next change saves it */ }
    setLaunchOfferPending(false);
    return true;
  };

  /**
   * Restore durable server-side crash/restart recovery using the shared restoring state so
   * Welcome and new-session detection never interfere while datasets hydrate. Preserves the
   * on-disk recovery snapshot until a subsequent verified durable save replaces it (or the user
   * explicitly dismisses/discards it) so a crash immediately after recovery never loses data.
   */
  const runServerRestore = async (
    status: CheckpointRecoveryStatus,
    kind: LaunchOffer,
    autoOptions?: { expectedGeneration?: number | null },
  ): Promise<boolean> => {
    setRestoring(true);
    setLaunchUi({ restoring: true });
    setLaunchOfferPending(true);
    try {
      const rec = status.recovery;
      const restoreOpts = kind === 'auto-reopen'
        ? {
            expectedDigest: rec?.content_digest ?? null,
            expectedUpdatedAt: rec?.updated_at ?? null,
            ...(autoOptions?.expectedGeneration != null ? { expectedGeneration: autoOptions.expectedGeneration } : {}),
            requireEmptyWorkspace: true,
          }
        : {
            expectedDigest: rec?.content_digest ?? null,
            expectedUpdatedAt: rec?.updated_at ?? null,
          };
      const { restored, verified } = await useCheckpointStore.getState().restoreRecoveryByProject(
        status.project_id ?? undefined,
        restoreOpts,
      );
      adoptOpenDatasets();
      if (restored && verified) {
        launchRestoreCompletedRef.current = true;
        retireLaunchArbitrationRef.current?.();
        setServerOffer(null);
        setServerRecoveryDismissed(true);
        setOffer(null);
        setDismissed(true);
        useCheckpointStore.getState().setServerRecoveryOfferActive(false);
        setLaunchOfferPending(false);
        return true;
      }
      if (restored && !verified) {
        // Backend committed the workspace, but displayed-read verification did not pass:
        // preserve the on-disk recovery snapshot and keep the warning/retry path available.
        if (kind === 'auto-reopen') setServerOffer('recover');
        return false;
      }
      if (kind === 'auto-reopen') setServerOffer('reopen');
      return false;
    } finally {
      setRestoring(false);
      setLaunchUi({ restoring: false });
    }
  };

  const handleRestore = async (entry = autoSave) => {
    if (!entry) return;
    await runRestore(entry, offer);
  };

  useEffect(() => {
    let cancelled = false;
    setLaunchUi({ deciding: true });
    useCheckpointStore.getState().setLaunchDecisionPending(true);
    // Storage that never answers (blocked IndexedDB) must not keep the Welcome card away for good.
    // (It also caps the wait for the datasets below.)
    const decidingTimer = window.setTimeout(() => setLaunchUi({ deciding: false }), DECIDING_WELCOME_MS);
    // The datasets the server already had (CLI launches). Keep an explicit tri-state
    // (unknown | failed | empty | populated) AND bind to the startup workspace generation so a
    // slow, failing, or pre-mutation /api/datasets response NEVER authorizes automatic workspace
    // replacement over newly created work (N2).
    const initialGen = getWorkspaceGeneration();
    const initialObsGen = getObservedWorkspaceGeneration();
    const startupIds: Promise<{ ok: true; ids: string[]; workspaceGeneration: number | null } | { ok: false }> = getDatasets()
      .then(res => ({
        ok: true as const,
        ids: (res.datasets ?? []).map((d: { id: string }) => d.id),
        workspaceGeneration: typeof (res as { workspace_generation?: unknown }).workspace_generation === 'number'
          ? (res as { workspace_generation: number }).workspace_generation
          : null,
      }))
      .catch(() => ({ ok: false as const }));
    let unsubscribe = () => {};
    let stopWatching = () => {};
    const startupShown = startupIds.then(res => new Promise<void>(resolve => {
      const ids = res.ok ? res.ids : [];
      if (cancelled || ids.length === 0 || useBrowserStore.getState().datasets.length > 0) { resolve(); return; }
      unsubscribe = useBrowserStore.subscribe(s => {
        if (s.datasets.length > 0) { unsubscribe(); resolve(); }
      });
      // The cap: stop listening once the card is released anyway.
      window.setTimeout(() => { unsubscribe(); resolve(); }, DECIDING_WELCOME_MS);
    }));
    const decidedNoOffer = () => {
      useCheckpointStore.getState().setLaunchDecisionPending(false);
      void startupShown.then(() => {
        if (cancelled) return;
        window.clearTimeout(decidingTimer);
        setLaunchUi({ deciding: false });
      });
    };

    // Unified, non-blocking launch decision across independent sources:
    // - IndexedDB autosave (never timed out or dropped if slow; retains unresolved-source protection)
    // - Durable server recovery (resolves independently via its own status/launch payload, with retry on error)
    // - Startup CLI datasets (UI banners present after bounded wait; automatic restore requires confirmed empty!)
    let recoveryRetryTimer: number | undefined;
    let recoveryRetryAttempt = 0;
    let startupWaitTimer: number | undefined;
    let idbLaunchWaitTimer: number | undefined;
    let serverAutoReopenTimer: number | undefined;
    let serverAutoReopenCancelled = false;
    let serverIdbWaitDone = false;
    let launchRestoreCompleted = false;
    // Single launch auto-restore owner: at most one source (IDB or server) may ever run auto-reopen.
    let autoRestoreOwner: 'idb' | 'server' | null = null;
    let idbSettled = false;
    let srvSettled = false;
    let idbOfferActive: LaunchOffer = null;
    let srvOfferActive: LaunchOffer = null;
    let startupDatasetsState: 'unknown' | 'failed' | 'empty' | 'populated' = 'unknown';
    let startupInspectedGen: number | null = null;
    let cliIdsResolved: string[] | null = null;
    let pendingServerAutoStatus: CheckpointRecoveryStatus | null = null;
    let pendingIdbAutoEntry: AutoSaveEntry | null = null;
    let latestLaunch: LaunchInfo | null = null;
    let tabHeartbeatStarted = false;
    let idbPresenceCheckDone = false;

    const cancelServerAutoReopen = () => {
      serverAutoReopenCancelled = true;
      pendingServerAutoStatus = null;
      if (serverAutoReopenTimer !== undefined) {
        window.clearTimeout(serverAutoReopenTimer);
        serverAutoReopenTimer = undefined;
      }
    };

    const ensureTabHeartbeat = (launch: LaunchInfo | null) => {
      if (!launch || tabHeartbeatStarted || cancelled) return;
      tabHeartbeatStarted = true;
      startTabHeartbeat(launch.boot_id);
    };

    const recordLaunchInfo = (launch: LaunchInfo | null) => {
      if (!launch) return;
      if (!latestLaunch) latestLaunch = launch;
      // Once IDB's initial other-tab check has finished (or launch restoration already completed),
      // register tab presence immediately regardless of which endpoint supplied launch metadata (M13).
      if (idbPresenceCheckDone || launchRestoreCompleted || launchRestoreCompletedRef.current) {
        ensureTabHeartbeat(latestLaunch);
      }
    };

    // Retire BOTH launch sources' arbitration state once either restore completes (R5-5)
    // so a delayed callback from the losing source can NEVER reinstate launchOfferPending,
    // while ALWAYS ensuring tab-presence heartbeat registration succeeds (R6-5, M13).
    retireLaunchArbitrationRef.current = () => {
      launchRestoreCompleted = true;
      idbPresenceCheckDone = true;
      cancelServerAutoReopen();
      pendingIdbAutoEntry = null;
      srvOfferActive = null;
      idbOfferActive = null;
      srvSettled = true;
      idbSettled = true;
      setLaunchOfferPending(false);
      useCheckpointStore.getState().setLaunchDecisionPending(false);
      useCheckpointStore.getState().setServerRecoveryOfferActive(false);
      if (latestLaunch) {
        ensureTabHeartbeat(latestLaunch);
      } else {
        void launchPromise.then(l => recordLaunchInfo(l));
      }
    };

    const hasStartedNewWork = (cliIds: string[]) => {
      const now = useBrowserStore.getState();
      if (useCheckpointStore.getState().dirtySinceCheckpoint) return true;
      return now.datasets.some(d => !cliIds.includes(d.id))
        || (now._historyStack ?? []).some(snapshot => snapshot.kind !== 'navigation');
    };

    const startupWorkspaceStillUnchanged = (): boolean => {
      const curGen = getWorkspaceGeneration();
      const curObs = getObservedWorkspaceGeneration();
      // Anchor startup decision to initialGen (if already adopted at mount) or startupInspectedGen.
      // Initial null -> startupInspectedGen adoption (e.g. null -> 1) is NOT a workspace replacement (M09),
      // while any genuinely newer generation (> anchorGen) cancels automatic reopen (N2).
      const anchorGen = initialGen ?? startupInspectedGen;
      if (anchorGen !== null) {
        if (curGen !== null && curGen > anchorGen) return false;
        if (curObs !== null && curObs > anchorGen) return false;
      } else if (initialObsGen !== null) {
        if (curGen !== null && curGen > initialObsGen) return false;
        if (curObs !== null && curObs > initialObsGen) return false;
      }
      return true;
    };

    const tryDispatchPendingAutoReopen = () => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      if (autoRestoreOwner !== null) return;
      // N2: NEVER automatically replace the workspace until /api/datasets confirms an empty startup
      // workspace AND neither workspace generation nor local state has advanced since mount!
      if (startupDatasetsState !== 'empty') return;
      if (!startupWorkspaceStillUnchanged()) {
        cancelServerAutoReopen();
        pendingIdbAutoEntry = null;
        return;
      }
      const liveCliIds = cliIdsResolved ?? [];
      if (liveCliIds.length > 0 || hasStartedNewWork(liveCliIds)) return;

      if (pendingIdbAutoEntry && idbOfferActive === 'auto-reopen') {
        cancelServerAutoReopen();
        autoRestoreOwner = 'idb';
        const entry = pendingIdbAutoEntry;
        pendingIdbAutoEntry = null;
        void restoreAuto(entry, { expectedGeneration: startupInspectedGen ?? initialGen });
        return;
      }

      if (
        pendingServerAutoStatus
        && srvOfferActive === 'auto-reopen'
        && !serverAutoReopenCancelled
        && idbOfferActive === null
      ) {
        if (idbSettled || serverIdbWaitDone) {
          autoRestoreOwner = 'server';
          const status = pendingServerAutoStatus;
          pendingServerAutoStatus = null;
          void runServerRestore(status, 'auto-reopen', {
            expectedGeneration: startupInspectedGen ?? initialGen,
          });
        } else if (serverAutoReopenTimer === undefined) {
          serverAutoReopenTimer = window.setTimeout(() => {
            serverAutoReopenTimer = undefined;
            serverIdbWaitDone = true;
            tryDispatchPendingAutoReopen();
          }, STARTUP_IDS_WAIT_MS);
        }
      }
    };

    const updateDecisionState = () => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      if (srvSettled) {
        useCheckpointStore.getState().setLaunchDecisionPending(false);
      }
      if (idbOfferActive || srvOfferActive) {
        window.clearTimeout(decidingTimer);
        setLaunchUi({ deciding: false });
        // Hold autosave overwrites whenever a Welcome reopen or server recovery offer is active,
        // or while IndexedDB has not settled yet.
        setLaunchOfferPending(
          (idbOfferActive !== null && idbOfferActive !== 'recover')
          || srvOfferActive !== null
          || !idbSettled,
        );
        return;
      }
      if (idbSettled && srvSettled) {
        decidedNoOffer();
        setLaunchOfferPending(false);
        return;
      }
      if (idbSettled && !srvSettled) {
        // IDB settled with no offer; do not let a slow/hung server recovery call block IDB saves.
        // Server recovery remains independently protected by `launchDecisionPending: true`.
        setLaunchOfferPending(false);
      }
      // If !idbSettled && srvSettled with no server offer, leave launchOfferPending undecided
      // so a late-resolving IndexedDB crash snapshot stays protected until it settles.
    };

    const fetchRecoveryResult = () =>
      getRecoveryStatus().then(
        status => ({ ok: true as const, status }),
        () => ({ ok: false as const, status: null }),
      );

    const applyServerRecoveryStatus = (
      recStatus: CheckpointRecoveryStatus | null,
      launch: LaunchInfo | null,
      cliIds: string[],
    ) => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) {
        const fallbackLaunch = (launch ?? recStatus?.launch ?? null) as LaunchInfo | null;
        if (fallbackLaunch) recordLaunchInfo(fallbackLaunch);
        return;
      }
      useCheckpointStore.getState().setServerRecoveryStatusUnknown(false);
      const effectiveLaunch = (launch ?? recStatus?.launch ?? null) as LaunchInfo | null;
      if (effectiveLaunch) {
        recordLaunchInfo(effectiveLaunch);
      }
      const othersLive = effectiveLaunch ? otherTabLive(effectiveLaunch.boot_id) : false;
      const preference = getLastSessionPreference();
      let nextSrv = decideServerRecoveryOffer(recStatus, effectiveLaunch, {
        preference, otherTabLive: othersLive,
      });
      const startedAlready = hasStartedNewWork(cliIds);
      if (nextSrv === 'discard' && recStatus?.recovery) {
        supersedeLastSession();
        void clearRecoverySnapshot(recStatus.project_id ?? undefined, {
          expectedDigest: recStatus.recovery.content_digest ?? null,
          expectedUpdatedAt: recStatus.recovery.updated_at ?? null,
        }).catch(() => {});
        nextSrv = null;
      }
      if ((nextSrv === 'reopen' || nextSrv === 'auto-reopen') && (startedAlready || cliIds.length > 0 || startupDatasetsState === 'populated')) {
        supersedeLastSession();
        cancelServerAutoReopen();
        nextSrv = null;
      }
      // If /api/datasets already failed, never auto-reopen over an unknown workspace; offer manual reopen.
      if (nextSrv === 'auto-reopen' && startupDatasetsState === 'failed') {
        nextSrv = 'reopen';
      }
      if (!recStatus?.recovery) nextSrv = null;
      // If IDB already claimed automatic restoration, never queue a competing server auto-reopen.
      if (nextSrv === 'auto-reopen' && autoRestoreOwner !== null) {
        nextSrv = null;
      }

      srvSettled = true;
      srvOfferActive = nextSrv;
      if (nextSrv && recStatus?.recovery) {
        if (nextSrv === 'recover' && startedAlready) {
          adoptOpenDatasets();
          setServerRecoveryDismissed(false);
        }
        setServerRecovery(recStatus);
        setServerOffer(nextSrv);
        setServerRecoveryDismissed(false);
        // Set synchronously so background recovery cannot race before the next React effect flush.
        useCheckpointStore.getState().setServerRecoveryOfferActive(true);
      }
      updateDecisionState();
      if (nextSrv === 'auto-reopen' && recStatus?.recovery && !serverAutoReopenCancelled && autoRestoreOwner === null) {
        pendingServerAutoStatus = recStatus;
        if (idbSettled) {
          serverIdbWaitDone = true;
          tryDispatchPendingAutoReopen();
        } else if (serverAutoReopenTimer === undefined) {
          // Give fast IndexedDB a brief moment to settle first; tryDispatchPendingAutoReopen
          // still gates actual dispatch on startupDatasetsState === 'empty' (N2).
          serverAutoReopenTimer = window.setTimeout(() => {
            serverAutoReopenTimer = undefined;
            serverIdbWaitDone = true;
            tryDispatchPendingAutoReopen();
          }, STARTUP_IDS_WAIT_MS);
        }
      }
    };

    let recoveryRetryInFlight = false;
    const runRecoveryStatusReconcile = () => {
      if (cancelled || recoveryRetryInFlight || !useCheckpointStore.getState().serverRecoveryStatusUnknown) return;
      if (recoveryRetryTimer !== undefined) {
        window.clearTimeout(recoveryRetryTimer);
        recoveryRetryTimer = undefined;
      }
      recoveryRetryInFlight = true;
      void fetchRecoveryResult().then(res => {
        recoveryRetryInFlight = false;
        if (cancelled) return;
        if (!res.ok) {
          scheduleRecoveryStatusRetry();
          return;
        }
        // Always reconcile serverRecoveryStatusUnknown and launch heartbeat independently of
        // whether IDB already completed launch recovery (R5-5, M12, M13).
        useCheckpointStore.getState().setServerRecoveryStatusUnknown(false);
        const recLaunch = (res.status?.launch ?? null) as LaunchInfo | null;
        if (recLaunch) recordLaunchInfo(recLaunch);
        if (launchRestoreCompleted || launchRestoreCompletedRef.current) return;
        applyServerRecoveryStatus(res.status, latestLaunch, cliIdsResolved ?? []);
      });
    };

    const scheduleRecoveryStatusRetry = () => {
      if (cancelled || recoveryRetryTimer !== undefined) return;
      // Capped backoff retry (never permanently stops retrying while serverRecoveryStatusUnknown is true) (M12).
      const idx = Math.min(recoveryRetryAttempt++, RECOVERY_STATUS_RETRY_MS.length - 1);
      const delay = RECOVERY_STATUS_RETRY_MS[idx];
      recoveryRetryTimer = window.setTimeout(() => {
        recoveryRetryTimer = undefined;
        runRecoveryStatusReconcile();
      }, delay);
    };

    const onRecoveryReconnect = () => {
      if (useCheckpointStore.getState().serverRecoveryStatusUnknown) {
        runRecoveryStatusReconcile();
      }
    };
    window.addEventListener('focus', onRecoveryReconnect);
    window.addEventListener('online', onRecoveryReconnect);

    const startupIdsBounded = Promise.race([
      startupIds.then(r => (r.ok ? r.ids : null)),
      new Promise<string[] | null>(resolve => {
        startupWaitTimer = window.setTimeout(() => resolve(null), STARTUP_IDS_WAIT_MS);
      }),
    ]);

    const idbPromise = loadAutoSave().catch(() => null as AutoSaveEntry | null);
    const launchPromise = getLaunchInfo().then(
      info => {
        recordLaunchInfo(info);
        return info;
      },
      () => null as LaunchInfo | null,
    );
    const recoveryPromise = fetchRecoveryResult();

    // Source 1 (Server durable recovery): resolves independently without waiting for IndexedDB
    // or a slow /api/session/launch whenever recovery status already includes launch metadata.
    void Promise.all([recoveryPromise, startupIdsBounded]).then(async ([recResult, quickCliIds]) => {
      if (cancelled) return;
      if (recResult.ok && recResult.status?.launch) {
        recordLaunchInfo(recResult.status.launch as LaunchInfo);
      }
      if (launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      const cliIds = cliIdsResolved ?? quickCliIds ?? [];
      if (!recResult.ok) {
        useCheckpointStore.getState().setServerRecoveryStatusUnknown(true);
        srvSettled = true;
        srvOfferActive = null;
        updateDecisionState();
        scheduleRecoveryStatusRetry();
        return;
      }
      const effectiveLaunch = ((recResult.status?.launch as LaunchInfo | undefined) ?? latestLaunch ?? await Promise.race([
        launchPromise,
        new Promise<LaunchInfo | null>(resolve => window.setTimeout(() => resolve(null), STARTUP_IDS_WAIT_MS)),
      ])) as LaunchInfo | null;
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      applyServerRecoveryStatus(recResult.status, effectiveLaunch, cliIds);
    }).catch(() => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      srvSettled = true;
      srvOfferActive = null;
      updateDecisionState();
    });

    // Source 2 (IndexedDB autosave): NEVER timed out or dropped; once IDB settles, bound the wait
    // on /api/session/launch so a hung launch endpoint never stalls IDB crash recovery indefinitely.
    void Promise.all([idbPromise, startupIdsBounded]).then(async ([entry, quickCliIds]) => {
      if (cancelled) return;
      if (launchRestoreCompleted || launchRestoreCompletedRef.current) {
        if (latestLaunch) {
          ensureTabHeartbeat(latestLaunch);
        } else {
          void launchPromise.then(l => ensureTabHeartbeat(l));
        }
        return;
      }
      const launch = latestLaunch ?? await Promise.race([
        launchPromise,
        new Promise<LaunchInfo | null>(resolve => {
          idbLaunchWaitTimer = window.setTimeout(() => {
            idbLaunchWaitTimer = undefined;
            resolve(latestLaunch);
          }, STARTUP_IDS_WAIT_MS);
        }),
      ]);
      if (idbLaunchWaitTimer !== undefined) {
        window.clearTimeout(idbLaunchWaitTimer);
        idbLaunchWaitTimer = undefined;
      }
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;

      const cliIds = cliIdsResolved ?? quickCliIds ?? [];
      const othersLive = launch ? otherTabLive(launch.boot_id) : false;
      const preference = getLastSessionPreference();
      const decide = (others: boolean) => decideLaunchOffer(entry, launch, {
        hasWork: autoSaveHasWork, preference, otherTabLive: others,
      });
      let nextIdb = decide(othersLive);

      // Held back only because another page of this run looked live: if that page crashed (its beat expires
      // rather than closing), the recovery is offered then.
      if (!nextIdb && othersLive && launch && entry && decide(false) === 'recover') {
        stopWatching = watchOtherTabs(launch.boot_id, how => {
          if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current || how !== 'crashed') return;
          void loadAutoSave().then(latest => {
            if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current || !latest || otherTabLive(launch.boot_id)) return;
            const delayed = decideLaunchOffer(latest, launch, {
              hasWork: autoSaveHasWork, preference: getLastSessionPreference(), otherTabLive: false,
            });
            if (delayed !== 'recover') return;
            setAutoSave(latest);
            setOffer('recover');
            setLaunchOfferPending(false);
          }).catch(() => {});
        });
      }
      // Decided: from now on this page counts as open (after the check, so two tabs opened together after a
      // crash both offer the restore). If launch was slow/failed, recordLaunchInfo attaches heartbeat as soon
      // as EITHER /api/session/launch OR /api/checkpoints/recovery supplies launch metadata (M13).
      idbPresenceCheckDone = true;
      if (launch ?? latestLaunch) {
        ensureTabHeartbeat(launch ?? latestLaunch);
      } else {
        void launchPromise.then(l => recordLaunchInfo(l));
      }

      const startedAlready = hasStartedNewWork(cliIds);
      const prevBootId = launch?.previous_boot_id ?? null;
      const matchesPreviousBoot = !prevBootId
        || (entry?.bootId !== null && entry?.bootId !== undefined && entry.bootId === prevBootId);

      if (nextIdb === 'discard') {
        supersedeLastSession();
        void clearAutoSave(entry?.timestamp);
        nextIdb = null;
      }
      if ((nextIdb === 'reopen' || nextIdb === 'auto-reopen') && (startedAlready || cliIds.length > 0 || startupDatasetsState === 'populated')) {
        if (!matchesPreviousBoot && entry && (entry.acted || autoSaveHasWork(entry.state))) {
          nextIdb = 'recover';
        } else {
          supersedeLastSession();
          nextIdb = null;
        }
      }
      if (nextIdb === 'auto-reopen' && startupDatasetsState === 'failed') {
        nextIdb = 'reopen';
      }
      if (!entry) nextIdb = null;

      // Single auto-restore owner: if server recovery already started auto-restoring, never run a
      // second competing IDB auto-restore over it!
      if (nextIdb === 'auto-reopen' && autoRestoreOwner !== null) {
        nextIdb = null;
      }

      idbSettled = true;
      idbOfferActive = nextIdb;

      if (nextIdb && entry) {
        if (nextIdb === 'recover' && startedAlready) {
          adoptOpenDatasets();
          setDismissed(false);
        }
        setAutoSave(entry);
        setOffer(nextIdb);
      }
      updateDecisionState();

      if (nextIdb === 'auto-reopen' && entry) {
        cancelServerAutoReopen();
        pendingIdbAutoEntry = entry;
        tryDispatchPendingAutoReopen();
      } else if (nextIdb === null) {
        // IDB settled with no offer; if server recovery is waiting on IDB, it can proceed once startup is empty.
        tryDispatchPendingAutoReopen();
      }
    }).catch(() => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      idbPresenceCheckDone = true;
      idbSettled = true;
      idbOfferActive = null;
      if (latestLaunch) ensureTabHeartbeat(latestLaunch);
      updateDecisionState();
      tryDispatchPendingAutoReopen();
      void launchPromise.then(launch => recordLaunchInfo(launch));
    });

    // Reconcile startup CLI datasets whenever /api/datasets settles (even if slower than STARTUP_IDS_WAIT_MS).
    void startupIds.then(res => {
      if (cancelled || launchRestoreCompleted || launchRestoreCompletedRef.current) return;
      if (!res.ok) {
        startupDatasetsState = 'failed';
        cancelServerAutoReopen();
        pendingIdbAutoEntry = null;
        if (idbOfferActive === 'auto-reopen') {
          idbOfferActive = 'reopen';
          setOffer('reopen');
        }
        if (srvOfferActive === 'auto-reopen') {
          srvOfferActive = 'reopen';
          setServerOffer('reopen');
        }
        updateDecisionState();
        return;
      }
      const ids = res.ids;
      startupInspectedGen = res.workspaceGeneration;
      cliIdsResolved = ids;
      setStartupDatasetIds(new Set(ids));
      if (ids.length > 0 || !startupWorkspaceStillUnchanged()) {
        startupDatasetsState = 'populated';
        cancelServerAutoReopen();
        pendingIdbAutoEntry = null;
        if (idbOfferActive === 'reopen' || idbOfferActive === 'auto-reopen') {
          supersedeLastSession();
          idbOfferActive = null;
          setOffer(null);
          setDismissed(true);
        }
        if (srvOfferActive === 'reopen' || srvOfferActive === 'auto-reopen') {
          supersedeLastSession();
          srvOfferActive = null;
          setServerOffer(null);
          setServerRecoveryDismissed(true);
          useCheckpointStore.getState().setServerRecoveryOfferActive(false);
        }
        updateDecisionState();
      } else {
        startupDatasetsState = 'empty';
        tryDispatchPendingAutoReopen();
      }
    });

    return () => {
      cancelled = true;
      retireLaunchArbitrationRef.current = null;
      window.removeEventListener('focus', onRecoveryReconnect);
      window.removeEventListener('online', onRecoveryReconnect);
      cancelServerAutoReopen();
      unsubscribe();
      stopWatching();
      stopTabHeartbeat();
      window.clearTimeout(decidingTimer);
      if (startupWaitTimer !== undefined) window.clearTimeout(startupWaitTimer);
      if (idbLaunchWaitTimer !== undefined) window.clearTimeout(idbLaunchWaitTimer);
      if (recoveryRetryTimer !== undefined) window.clearTimeout(recoveryRetryTimer);
      useCheckpointStore.getState().setLaunchDecisionPending(false);
      useCheckpointStore.getState().setServerRecoveryStatusUnknown(false);
      setLaunchUi({ deciding: false, offerShown: false, restoring: false, lastSession: null });
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Reopen without asking (remembered): say so while it runs, then step aside;
  // if it fails, ask instead.
  const restoreAuto = async (entry: AutoSaveEntry, opts?: { expectedGeneration?: number | null }) => {
    if (!(await runRestore(entry, 'auto-reopen', opts))) setOffer('reopen');
  };

  const visible = Boolean(autoSave && offer && !dismissed && !sessionStarted);
  // "Reopen last session" is a button of the Welcome card; the crash-recovery offer (and an automatic reopen's
  // note) is this banner.
  const onWelcome = visible && offer === 'reopen';
  const hasUndecidedServerRecovery = Boolean(
    serverRecovery?.recovery
    && serverOffer
    && !serverRecoveryDismissed
    && !sessionStarted,
  );
  const serverActive = Boolean(!visible && hasUndecidedServerRecovery);
  const serverOnWelcome = serverActive && serverOffer === 'reopen';
  const serverAutoReopen = serverActive && serverOffer === 'auto-reopen';
  const showServerRecovery = serverActive && serverOffer === 'recover';

  // Gone (a new dataset loaded, dismissed): the autosave goes on once no offer remains undecided.
  const wasOfferShown = useRef(false);
  const anyOfferVisible = visible || serverActive;
  const anyBannerShown = (visible && !onWelcome) || showServerRecovery || serverAutoReopen;
  useEffect(() => {
    if (wasOfferShown.current && !anyOfferVisible) setLaunchOfferPending(false);
    if (wasOfferShown.current || anyBannerShown) setLaunchUi({ offerShown: anyBannerShown });
    wasOfferShown.current = anyOfferVisible;
  }, [anyOfferVisible, anyBannerShown]);

  // Latest restore callbacks for the Welcome card's button.
  const restoreRef = useRef(handleRestore);
  restoreRef.current = handleRestore;
  const serverRestoreRef = useRef(runServerRestore);
  serverRestoreRef.current = runServerRestore;
  const savedAt = autoSave?.timestamp ?? 0;
  const summary = autoSave ? describeSavedSession(autoSave.state) : '';
  const serverRec = serverRecovery?.recovery ?? null;
  const serverSavedAt = serverRec ? (Date.parse(serverRec.updated_at) || 0) : 0;
  const serverSummary = serverRec ? formatCheckpointSummary(serverRec.summary) : '';

  useEffect(() => {
    if (onWelcome) {
      setLaunchUi({ lastSession: { summary, savedAt, reopen: () => void restoreRef.current() } });
    } else if (serverOnWelcome && serverRecovery) {
      setLaunchUi({
        lastSession: {
          summary: serverSummary,
          savedAt: serverSavedAt,
          reopen: () => void serverRestoreRef.current(serverRecovery, 'reopen'),
        },
      });
    } else {
      setLaunchUi({ lastSession: null });
    }
  }, [onWelcome, summary, savedAt, serverOnWelcome, serverRecovery, serverSummary, serverSavedAt]);

  useEffect(() => {
    // Keep server recovery protected even when an IndexedDB offer is currently displayed on top.
    useCheckpointStore.getState().setServerRecoveryOfferActive(hasUndecidedServerRecovery);
    return () => {
      useCheckpointStore.getState().setServerRecoveryOfferActive(false);
    };
  }, [hasUndecidedServerRecovery]);

  if (serverAutoReopen && serverRecovery?.recovery) {
    return (
      <div
        className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-brand-100 bg-brand-50 px-4 py-2 text-[12px] dark:border-brand-400/20 dark:bg-brand-400/10"
        role="region"
        aria-label="Reopening your last session"
        data-testid="reopen-last-session"
      >
        <RotateCcw size={14} aria-hidden="true" className="text-brand-700 dark:text-brand-300" />
        <span className="flex-1 text-gray-800 dark:text-gray-100">
          {restoring ? 'Reopening your last session' : 'Your last session'}
          {serverSummary && <span className="text-gray-600 dark:text-gray-300"> ({serverSummary})</span>}
          {serverSavedAt > 0 && <span className="ml-1 text-gray-500 dark:text-gray-400">from {formatTimeAgo(serverSavedAt)}</span>}
        </span>
      </div>
    );
  }

  if (showServerRecovery && serverRecovery?.recovery) {
    const rec = serverRecovery.recovery;
    const recTs = Date.parse(rec.updated_at);
    const recSummary = formatCheckpointSummary(rec.summary);
    const ckptCount = Math.max(serverRecovery.checkpoints_count ?? 0, savedCheckpointCount);
    const handleRecoverServer = async () => {
      await runServerRestore(serverRecovery, 'recover');
    };
    const handleOpenSavedCheckpoints = () => {
      if (serverRecovery.project_id) {
        void useCheckpointStore.getState().openProjectById(serverRecovery.project_id);
      } else {
        useCheckpointStore.getState().openDrawer();
      }
    };
    const handleDismissServer = () => {
      setServerRecoveryDismissed(true);
      void clearRecoverySnapshot(serverRecovery.project_id ?? undefined, {
        expectedDigest: rec.content_digest ?? null,
        expectedUpdatedAt: rec.updated_at ?? null,
      }).catch(() => {});
    };

    return (
      <div
        className="bg-amber-50 dark:bg-amber-900/30 border-b border-amber-200 dark:border-amber-700 px-4 py-2 flex flex-wrap items-center gap-2 text-sm"
        data-testid="server-recovery-banner"
      >
        <RotateCcw size={14} aria-hidden="true" className="text-amber-600 dark:text-amber-300 shrink-0" />
        <span className="text-amber-800 dark:text-amber-200 flex-1 min-w-[200px]">
          Interrupted workspace found
          {!Number.isNaN(recTs) && <span className="ml-1 text-amber-700 dark:text-amber-300">from {formatTimeAgo(recTs)}</span>}
          {rec.summary?.locus && (
            <span className="text-amber-600 dark:text-amber-400 ml-1">({rec.summary.locus})</span>
          )}
          <span className="text-amber-600 dark:text-amber-400 ml-1">— {recSummary}</span>
        </span>
        <button
          type="button"
          onClick={() => void handleRecoverServer()}
          disabled={restoring}
          className="px-3 py-1 rounded bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-white text-xs font-medium"
          data-testid="server-recovery-restore-button"
        >
          {restoring ? 'Recovering…' : 'Recover unsaved work'}
        </button>
        {ckptCount > 0 && (
          <button
            type="button"
            onClick={handleOpenSavedCheckpoints}
            disabled={restoring}
            className="px-3 py-1 rounded border border-amber-300 dark:border-amber-600 bg-white/80 dark:bg-amber-950/40 hover:bg-white dark:hover:bg-amber-900/50 text-amber-800 dark:text-amber-200 text-xs font-medium"
            data-testid="server-recovery-open-checkpoints"
          >
            Open saved checkpoints ({ckptCount})
          </button>
        )}
        <button
          type="button"
          onClick={handleDismissServer}
          disabled={restoring}
          className="px-3 py-1 rounded bg-gray-200 dark:bg-gray-700 hover:bg-gray-300 dark:hover:bg-gray-600 text-gray-600 dark:text-gray-300 text-xs font-medium"
          data-testid="server-recovery-dismiss-button"
        >
          Dismiss
        </button>
      </div>
    );
  }

  if (!visible || !autoSave || onWelcome) return null;

  const handleDismiss = () => {
    supersedeLastSession();
    setDismissed(true);
    // Keep launchOfferPending true if a separate durable server recovery offer is still undecided,
    // and never silently delete the server recovery snapshot when dismissing an IndexedDB offer.
    setLaunchOfferPending(hasUndecidedServerRecovery);
    void clearAutoSave(autoSave.timestamp);
  };

  if (offer === 'auto-reopen') {
    // Reopened without asking (the remembered choice): a note while it runs.
    return (
      <div
        className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-brand-100 bg-brand-50 px-4 py-2 text-[12px] dark:border-brand-400/20 dark:bg-brand-400/10"
        role="region"
        aria-label="Reopening your last session"
        data-testid="reopen-last-session"
      >
        <RotateCcw size={14} aria-hidden="true" className="text-brand-700 dark:text-brand-300" />
        <span className="flex-1 text-gray-800 dark:text-gray-100">
          {restoring ? 'Reopening your last session' : 'Your last session'}
          {summary && <span className="text-gray-600 dark:text-gray-300"> ({summary})</span>}
          <span className="ml-1 text-gray-500 dark:text-gray-400">from {formatTimeAgo(autoSave.timestamp)}</span>
        </span>
      </div>
    );
  }

  const datasetCount = autoSave.state.datasets?.length ?? 0;

  return (
    <div className="bg-amber-50 dark:bg-amber-900/30 border-b border-amber-200 dark:border-amber-700 px-4 py-2 flex items-center gap-3 text-sm" data-testid="crash-recovery-banner">
      <span className="text-amber-700 dark:text-amber-300 flex-1">
        Unsaved session found from {formatTimeAgo(autoSave.timestamp)}
        {autoSave.state.chrom && (
          <span className="text-amber-500 dark:text-amber-400 ml-1">
            ({autoSave.state.chrom}:{autoSave.state.start?.toLocaleString()}-{autoSave.state.end?.toLocaleString()})
          </span>
        )}
        {datasetCount > 0 && (
          <span className="text-amber-500 dark:text-amber-400 ml-1">
            — {datasetCount} dataset{datasetCount !== 1 ? 's' : ''}
          </span>
        )}
      </span>
      <button
        onClick={() => void handleRestore()}
        disabled={restoring}
        className="px-3 py-1 rounded bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-white text-xs font-medium"
      >
        {restoring ? 'Restoring...' : 'Restore'}
      </button>
      {savedCheckpointCount > 0 && (
        <button
          type="button"
          onClick={() => useCheckpointStore.getState().openDrawer()}
          disabled={restoring}
          className="px-3 py-1 rounded border border-amber-300 dark:border-amber-600 bg-white/80 dark:bg-amber-950/40 hover:bg-white dark:hover:bg-amber-900/50 text-amber-800 dark:text-amber-200 text-xs font-medium"
          data-testid="crash-recovery-open-checkpoints"
        >
          Open checkpoints ({savedCheckpointCount})
        </button>
      )}
      <button
        onClick={handleDismiss}
        disabled={restoring}
        className="px-3 py-1 rounded bg-gray-200 dark:bg-gray-700 hover:bg-gray-300 dark:hover:bg-gray-600 text-gray-600 dark:text-gray-300 text-xs font-medium"
      >
        Dismiss
      </button>
    </div>
  );
}
