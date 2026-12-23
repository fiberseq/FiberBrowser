import { getChromosomes } from '../api/reference';
import { findChromInfo } from './chromAliases';
import { useBrowserStore } from '../stores/browserStore';
import { getObservedWorkspaceGeneration, getWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';
import { useCheckpointStore } from '../stores/checkpointStore';

export interface ShowLoadedReferenceOptions {
  /** Caller-supplied staleness predicate (e.g. same-generation supersession). */
  isStale?: () => boolean;
  expectedGeneration?: number | null;
  expectedProjectId?: string | null;
}

/**
 * After a new reference loads: refresh (chromosome list, genes, tracks) and,
 * when the current chromosome isn't in it, go to the start of its first one.
 *
 * Guards every state mutation against workspace replacement, project switching,
 * active-reference changes, and same-generation supersession (R15-H10).
 */
let showSeq = 0;
export async function showLoadedReference(options?: ShowLoadedReferenceOptions): Promise<void> {
  const mine = ++showSeq;
  const startGen = options?.expectedGeneration !== undefined ? options.expectedGeneration : getWorkspaceGeneration();
  const startObsGen = getObservedWorkspaceGeneration();
  const startProj = options?.expectedProjectId !== undefined
    ? options.expectedProjectId
    : (useCheckpointStore.getState().projectId ?? null);
  const initialStore = useBrowserStore.getState();
  const startGenome = initialStore.currentGenome ?? null;
  const startFastaPath = initialStore.fastaPath ?? null;

  const isStaleNav = (): boolean => {
    if (mine !== showSeq) return true;
    if (options?.isStale?.()) return true;
    const curGen = getWorkspaceGeneration();
    const curObs = getObservedWorkspaceGeneration();
    const curProj = useCheckpointStore.getState().projectId ?? null;
    if (startGen !== null && curGen !== null && curGen !== startGen) return true;
    if (startObsGen !== null && curObs !== null && curObs !== startObsGen) return true;
    if (startGen !== null && curObs !== null && curObs > startGen) return true;
    if (startProj !== null && curProj !== null && curProj !== startProj) return true;
    const curStore = useBrowserStore.getState();
    if ((curStore.currentGenome ?? null) !== startGenome || (curStore.fastaPath ?? null) !== startFastaPath) {
      return true;
    }
    return false;
  };

  if (isStaleNav()) return;
  useBrowserStore.getState().triggerRefresh();
  try {
    const res = await getChromosomes();
    if (isStaleNav()) return;     // a newer reference or workspace replacement decides the view (R15-H10)
    const store = useBrowserStore.getState();
    store.setChroms(res.chroms);
    if (res.chroms.length > 0 && !res.chroms.some(c => c.name === store.chrom)) {
      // The same contig under the new reference's name keeps the view; else the first contig.
      const alias = findChromInfo(res.chroms, store.chrom);
      if (alias) store.setViewport(alias.name, store.start, Math.min(store.end, alias.size));
      else {
        const first = res.chroms[0];
        store.setViewport(first.name, 0, Math.min(20000, first.size));
      }
    }
  } catch { /* the refresh fetches the chromosome list too */ }
}
