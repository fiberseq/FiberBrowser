/**
 * Automatic safety checkpoints before destructive operations (Checkpoints Phase 2).
 *
 * Triggered ONLY before destructive steps:
 *  - replacing a session
 *  - changing the main reference (when datasets/analysis exist)
 *  - merging or unmerging datasets
 *  - replacing an existing clustering
 *  - restoring / branching another checkpoint (handled inside checkpointStore)
 *
 * Never triggered for panning, zooming, sorting, or small filter/selection changes.
 */
import { useBrowserStore } from '../../stores/browserStore';
import { useCheckpointStore } from '../../stores/checkpointStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { releaseProtectionToken } from '../../api/checkpoints';
import { useGalleryStore } from '../plots/gallery';
import { getWorkspaceGeneration } from './workspaceGeneration';
import {
  checkpointsEnabledHere,
  workspaceHasExistingClustering,
  workspaceHasProtectableWork,
} from './summary';

export type DestructiveReason =
  | 'before_session_replace'
  | 'before_reference_change'
  | 'before_dataset_merge'
  | 'before_dataset_unmerge'
  | 'before_dataset_remove'
  | 'before_clustering_replace'
  | 'before_restore'
  | 'before_branch';

export interface DestructiveGuardResult {
  proceed: boolean;
  projectId: string | null;
  workspaceGeneration: number | null;
  backupCreated: boolean;
  protectionToken: string | null;
}

/**
 * Centralized dependency discovery for dataset removal (R10-H08, R11-H11):
 * aligned with datasetSlice.removeDataset's full removal inventory — checks dataset ID
 * AND every duplicated/split panel stateKey belonging to it across cluster assignments,
 * refills, model fits, saved clusters, footprint groups, pop-out children, filtered reads,
 * read filter sources, dataset/cluster profiles, sort/focus/order state, read pins/exclusions,
 * Gallery entries, and last-dataset overlays/peaks.
 */
export function datasetHasDependentWork(
  datasetId: string,
  state: ReturnType<typeof useBrowserStore.getState>,
): boolean {
  const keys = new Set<string>([datasetId]);
  for (const p of state.panels ?? []) {
    if (p && p.contentType === 'dataset' && p.datasetId === datasetId) {
      keys.add(p.stateKey ?? p.datasetId);
      if (p.id) keys.add(p.id);
    }
  }
  const hasAssignments = [...keys].some(
    k => state.clusterAssignments?.[k] && Object.keys(state.clusterAssignments[k]).length > 0,
  );
  if (hasAssignments) return true;
  const hasRefill = [...keys].some(k => Boolean(state.clusterRefillInfo?.[k]));
  if (hasRefill) return true;
  const fitKeys = state.clusterModelFitKeys ?? [];
  if (fitKeys.some(k => keys.has(k))) return true;
  const savedClusters = state.savedClusters ?? [];
  if (savedClusters.some(sc => sc && (keys.has((sc as { datasetId?: string }).datasetId ?? '') || keys.has((sc as { stateKey?: string }).stateKey ?? '')))) {
    return true;
  }
  // Align with datasetSlice.ts:498-509 removal inventory (R11-H11).
  const hasFiltered = [...keys].some(k => {
    const f = state.filteredReadIds?.[k] as Set<string> | string[] | null | undefined;
    return Boolean(f && (f instanceof Set ? f.size > 0 : Array.isArray(f) && f.length > 0));
  });
  if (hasFiltered) return true;
  if ([...keys].some(k => Boolean(state.readFilterSources?.[k]))) return true;
  if ([...keys].some(k => Boolean(state.datasetProfiles?.[k]))) return true;
  if ([...keys].some(k => Boolean(state.clusterProfiles?.[k]))) return true;
  if ([...keys].some(k => Array.isArray(state.readSortOrder?.[k]) && (state.readSortOrder?.[k]?.length ?? 0) > 0)) return true;
  if ([...keys].some(k => {
    const cf = state.clusterFocus?.[k] as Set<number> | number[] | null | undefined;
    return Boolean(cf && (cf instanceof Set ? cf.size > 0 : Array.isArray(cf) && cf.length > 0));
  })) return true;
  if ([...keys].some(k => {
    const sr = state.selectedReadIds?.[k] as Set<string> | string[] | undefined;
    return Boolean(sr && (sr instanceof Set ? sr.size > 0 : Array.isArray(sr) && sr.length > 0));
  })) return true;
  const hasFootprintGroups = (state.footprintGroups ?? []).some(
    g => g && (
      keys.has((g as { datasetId?: string }).datasetId ?? '')
      || keys.has((g as { sourceDatasetId?: string }).sourceDatasetId ?? '')
      || Boolean((g as { consensusJobId?: string }).consensusJobId)
    ),
  );
  if (hasFootprintGroups) return true;
  const hasChildPopout = (state.datasets ?? []).some(
    d => d && d.id !== datasetId && (d as { read_pool?: { source_dataset_id?: string } }).read_pool?.source_dataset_id === datasetId,
  );
  if (hasChildPopout) return true;
  const ra = useReadActionsStore.getState();
  const hasExcluded = [...keys].some(k => {
    const s = ra.excludedReadIds?.[k] as Set<string> | string[] | undefined;
    return Boolean(s && (s instanceof Set ? s.size > 0 : Array.isArray(s) && s.length > 0));
  });
  if (hasExcluded) return true;
  if ((state.datasets?.length ?? 0) <= 1) {
    if ((ra.pinnedReadIds?.length ?? 0) > 0) return true;
    if ((state.selectedPeaks?.size ?? 0) > 0 || (state.modificationOverlays?.length ?? 0) > 0) return true;
    if ((useGalleryStore.getState().entries ?? []).some(e => e && e.status !== 'working')) return true;
  }
  return false;
}

/**
 * Shared safety predicate across every destructive browser entry point (R12-H11):
 * treats explicit protectable work, dirty local changes, OR unverified restore state as
 * requiring automatic safety protection.
 */
export function needsSafetyBackup(
  browserState: ReturnType<typeof useBrowserStore.getState>,
  ckptState: Pick<ReturnType<typeof useCheckpointStore.getState>, 'dirtySinceCheckpoint' | 'verificationFailed'>,
): boolean {
  return workspaceHasProtectableWork(browserState) || ckptState.dirtySinceCheckpoint || ckptState.verificationFailed;
}

export async function guardDestructiveActionWithContext(options: {
  reason: DestructiveReason;
  name: string;
  actionLabel: string;
  requireExistingClustering?: boolean;
}): Promise<DestructiveGuardResult> {
  const initialProject = useCheckpointStore.getState().projectId;
  const initialGen = getWorkspaceGeneration();
  if (!checkpointsEnabledHere()) return { proceed: true, projectId: initialProject, workspaceGeneration: initialGen, backupCreated: false, protectionToken: null };
  const ckpt = useCheckpointStore.getState();
  const s = useBrowserStore.getState();
  // Always evaluate actual workspace protectable work FIRST — never bypass safety capture for a
  // populated, dirty, or unverified workspace just because the checkpoint store or prompt host
  // has not mounted yet (R10-H07, R12-H11).
  const hasWork = needsSafetyBackup(s, ckpt);
  if (!hasWork) {
    return { proceed: true, projectId: initialProject, workspaceGeneration: initialGen, backupCreated: false, protectionToken: null };
  }
  if (options.requireExistingClustering && !workspaceHasExistingClustering(s)) {
    return { proceed: true, projectId: initialProject, workspaceGeneration: initialGen, backupCreated: false, protectionToken: null };
  }

  const startGen = getWorkspaceGeneration();
  const startProject = useCheckpointStore.getState().projectId;

  const {
    proceed,
    checkpointId,
    protectionToken,
    projectId: backupProjectId,
    workspaceGeneration: backupGen,
  } = await useCheckpointStore.getState().saveAutomatic({
    name: options.name,
    reason: options.reason,
    actionLabel: options.actionLabel,
    waitForPending: true,
    requireConsentOnFailure: ckpt.dirtySinceCheckpoint || ckpt.verificationFailed,
  });
  if (!proceed) {
    if (protectionToken) void releaseProtectionToken(protectionToken, backupProjectId ?? startProject);
    return { proceed: false, projectId: startProject, workspaceGeneration: startGen, backupCreated: false, protectionToken: null };
  }

  // Verify another tab/window did not replace the workspace or switch projects while
  // we waited for the safety checkpoint or prompt (H03).
  const endGen = getWorkspaceGeneration();
  const endProject = useCheckpointStore.getState().projectId;
  const resolvedProject = startProject ?? backupProjectId ?? endProject ?? null;
  const resolvedGen = startGen ?? backupGen ?? endGen ?? null;
  if (
    (startGen !== null && endGen !== null && endGen !== startGen)
    || (backupGen != null && endGen !== null && endGen !== backupGen)
    || (startProject !== null && endProject !== null && endProject !== startProject)
    || (backupProjectId != null && endProject !== null && endProject !== backupProjectId)
  ) {
    if (protectionToken) void releaseProtectionToken(protectionToken, resolvedProject);
    useCheckpointStore.setState({
      error: {
        code: 'workspace_replaced',
        message: 'The workspace changed in another window while preparing the safety backup. Cancelled so the replacement workspace is not modified.',
        remediation: 'Review the updated workspace and repeat the action if still needed.',
      },
    });
    return { proceed: false, projectId: resolvedProject, workspaceGeneration: resolvedGen, backupCreated: Boolean(checkpointId), protectionToken: null };
  }

  return { proceed: true, projectId: resolvedProject, workspaceGeneration: resolvedGen, backupCreated: Boolean(checkpointId), protectionToken: protectionToken ?? null };
}

/**
 * Scoped destructive-action guard (R12-M04): carries initiating project, generation, and
 * protection token through ``action`` and always releases any unclaimed protection token
 * in ``finally`` so reservations neither leak nor expire prematurely.
 */
export async function withDestructiveActionGuard<T>(
  options: {
    reason: DestructiveReason;
    name: string;
    actionLabel: string;
    requireExistingClustering?: boolean;
  },
  action: (guard: DestructiveGuardResult) => Promise<T>,
): Promise<{ proceeded: true; result: T } | { proceeded: false; result: undefined }> {
  const guard = await guardDestructiveActionWithContext(options);
  if (!guard.proceed) return { proceeded: false, result: undefined };
  try {
    const result = await action(guard);
    return { proceeded: true, result };
  } finally {
    if (guard.protectionToken) {
      void releaseProtectionToken(guard.protectionToken, guard.projectId);
    }
  }
}

export async function guardDestructiveAction(options: {
  reason: DestructiveReason;
  name: string;
  actionLabel: string;
  requireExistingClustering?: boolean;
}): Promise<boolean> {
  const res = await guardDestructiveActionWithContext(options);
  return res.proceed;
}
