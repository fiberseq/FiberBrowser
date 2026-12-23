import { loadGenome } from '../api/reference';
import { getStatus } from '../api/status';
import { useBrowserStore } from '../stores/browserStore';
import { useGenomeCheckStore } from '../stores/genomeCheckStore';
import { autoSaveNow } from '../hooks/useAutoSave';
import { genomeLoadHasFasta } from './genomeAutoload';
import { showLoadedReference } from './referenceNavigation';
import { findDatasetReadsLocus } from './datasetReadsLocus';
import { isTopLocusStep } from './topLoci';
import { markReferenceChosen } from '../stores/referenceNoticeStore';
import { guardDestructiveActionWithContext } from '../features/checkpoints/autoCheckpoint';
import { releaseProtectionToken } from '../api/checkpoints';
import { getObservedWorkspaceGeneration, getWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';
import { useCheckpointStore } from '../stores/checkpointStore';
import { noteSequenceDigest, referenceKey } from '../utils/regionReference';

/** The FASTA path a registry load leaves on the page: the user's local file when the genome was there already. */
export function keptFastaPath(res: { already_loaded?: boolean; fasta_path?: string | null }): string | null {
  const path = res.already_loaded ? res.fasta_path ?? null : null;
  return path && !/^[a-z][a-z0-9+.-]*:\/\//i.test(path) ? path : null;
}

export interface RegistryGenomeLoadOptions {
  /** Show this dataset's reads once the genome is loaded (it was loaded for it). */
  goToDatasetId?: string;
  /** Skip automatic safety checkpoint when caller already guarded this reference change. */
  skipAutoBackup?: boolean;
}

let registryLoadOpSeq = 0;

/**
 * Load a registry genome (downloaded once into ~/.fiberhmm/genomes, then
 * from the cache) and update the app as the genome picker does: sequence,
 * genome id, a refresh, and the view (the data's start position, else the
 * same contig under the new names, else the first contig). Loaded for a
 * dataset (`goToDatasetId`, e.g. the genome-mismatch banner's Load dm6), the
 * view goes to that dataset's best-covered reads, fitted to them.
 */
export async function loadRegistryGenome(genomeId: string, options: RegistryGenomeLoadOptions = {}): Promise<{ success: boolean; error?: string }> {
  const myOpSeq = ++registryLoadOpSeq;
  let protToken: string | null = null;
  let protProj: string | null = null;
  let protGen: number | null = null;
  if (!options.skipAutoBackup) {
    const st = useBrowserStore.getState();
    const replacingRef = Boolean(st.hasFasta || (st.currentGenome && st.currentGenome !== genomeId));
    if (replacingRef) {
      const guard = await guardDestructiveActionWithContext({
        reason: 'before_reference_change',
        name: `Before switching reference to ${genomeId}`,
        actionLabel: `change the reference to ${genomeId}`,
      });
      if (!guard.proceed) {
        return { success: false, error: 'Reference change cancelled.' };
      }
      protToken = guard.protectionToken;
      protProj = guard.projectId;
      protGen = guard.workspaceGeneration;
    }
  }
  const checks = useGenomeCheckStore.getState();
  checks.setLoadingGenome(genomeId);
  const startGen = protGen ?? getWorkspaceGeneration();
  const startObsGen = getObservedWorkspaceGeneration();
  const startProjectId = protProj ?? useCheckpointStore.getState().projectId ?? null;
  const isStale = (): boolean => {
    if (myOpSeq !== registryLoadOpSeq) return true;
    const curGen = getWorkspaceGeneration();
    const curObs = getObservedWorkspaceGeneration();
    const curProj = useCheckpointStore.getState().projectId ?? null;
    if (startGen !== null && curGen !== null && curGen !== startGen) return true;
    if (startObsGen !== null && curObs !== null && curObs !== startObsGen) return true;
    if (startGen !== null && curObs !== null && curObs > startGen) return true;
    if (startProjectId !== null && curProj !== null && curProj !== startProjectId) return true;
    return false;
  };
  try {
    const loadOpts = {
      ...(protToken ? { protectionToken: protToken } : {}),
      ...(protProj ? { expectedProjectId: protProj } : {}),
      ...(protGen !== null ? { expectedGeneration: protGen } : {}),
    };
    const res = Object.keys(loadOpts).length > 0
      ? await loadGenome(genomeId, loadOpts)
      : await loadGenome(genomeId);
    if (isStale()) {
      return { success: false, error: 'Workspace changed while loading genome.' };
    }
    if (!res.success) {
      // A sequence committed before the failure: the reference contract refuses the first request that reads the
      // page's reference (utils/referenceContract, audit 63 e8).
      return { success: false, error: res.fasta_error || res.gtf_error || `Failed to load ${genomeId}` };
    }
    markReferenceChosen();
    const store = useBrowserStore.getState();
    store.setHasFasta(genomeLoadHasFasta(res));
    // Registry genomes are identified by id (a local-FASTA path would send reloads down the wrong branch); the
    // user's own FASTA of this genome (--fasta dm6.fa: only its annotation was loaded) keeps its name.
    const nextFastaPath = keptFastaPath(res);
    store.setFastaPath(nextFastaPath);
    store.setCurrentGenome(genomeId);
    if ('reference_sequence_digest' in res) {
      noteSequenceDigest(referenceKey(genomeId, nextFastaPath), res.reference_sequence_digest ?? null);
    }
    const status = await getStatus().catch(() => null);
    if (isStale()) {
      return { success: false, error: 'Workspace changed while finalizing genome load.' };
    }
    const datasetId = options.goToDatasetId;
    const atReads = datasetId && useBrowserStore.getState().datasets.some(d => d.id === datasetId)
      ? await findDatasetReadsLocus(datasetId, Math.max(1000, useBrowserStore.getState().end - useBrowserStore.getState().start)).catch(() => null)
      : null;
    if (isStale()) {
      return { success: false, error: 'Workspace changed while navigating to loaded genome.' };
    }
    const liveStore = useBrowserStore.getState();
    if (atReads && isTopLocusStep(atReads)) {
      liveStore.triggerRefresh();
      liveStore.setViewport(atReads.window.chrom, atReads.window.start, atReads.window.end);
    } else if (status?.initial_position) {
      liveStore.triggerRefresh();
      liveStore.setViewport(status.initial_position.chrom, status.initial_position.start, status.initial_position.end);
    } else {
      await showLoadedReference({
        isStale,
        expectedGeneration: startGen,
        expectedProjectId: startProjectId,
      });
    }
    if (!isStale()) {
      setTimeout(() => {
        if (!isStale()) void autoSaveNow();
      }, 500);
    }
    return { success: true };
  } catch (e) {
    return { success: false, error: e instanceof Error ? e.message : `Failed to load ${genomeId}` };
  } finally {
    if (protToken) void releaseProtectionToken(protToken, protProj);
    checks.setLoadingGenome(null);
    void useGenomeCheckStore.getState().refresh();
  }
}
