/**
 * Zustand store for Checkpoints Phase 2 UI, automatic safety capture, comparison,
 * storage settings, and multi-window synchronization.
 */
import { create } from 'zustand';
import {
  branchCheckpoint,
  compareCheckpoints,
  createCheckpoint,
  deleteCheckpoint,
  listCheckpoints,
  openCheckpointProject,
  releaseProtectionToken,
  restoreCheckpoint,
  restoreRecoverySnapshot,
  updateCheckpoint,
  updateCheckpointSettings,
  type CheckpointApiError,
  type CheckpointComparison,
  type CheckpointLimits,
  type CheckpointRecord,
  type CheckpointRecoveryRecord,
} from '../api/checkpoints';
import { useBrowserStore } from './browserStore';
import {
  broadcastCheckpointListChanged,
  broadcastWorkspaceReplaced,
} from '../features/checkpoints/windowSync';
import {
  checkpointsEnabledHere,
  workspaceHasProtectableWork,
} from '../features/checkpoints/summary';
import {
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
} from '../features/checkpoints/workspaceGeneration';
import type { CheckpointVerificationReport } from '../features/checkpoints/restore';
import { applyImportedState } from '../api/session';

export const DEFAULT_CHECKPOINT_LIMITS: CheckpointLimits = {
  max_manual_checkpoints: 50,
  max_auto_checkpoints: 10,
  auto_retention_days: 14,
  max_project_bytes: 1024 * 1024 * 1024,
};

/**
 * Design §8.5 / R8-H09 / R9-L02: ONLY explicit user/mode opt-outs skip safety capture silently.
 * Every other safety-checkpoint failure (unsupported Phase 3 state, active jobs, unsettled panel
 * scopes, storage quota, network errors) pauses and requires informed user consent.
 */
const EXPLICIT_OPT_OUT_CODES = new Set([
  'auto_checkpoints_disabled',
  'checkpoints_unavailable_in_mode',
]);

const STALE_CONFLICT_CODES = new Set([
  'workspace_replaced',
  'project_switched',
  'stale_reference',
  'reference_mismatch',
  'lab_session_changed',
]);

let refreshRequestSeq = 0;
let compareRequestSeq = 0;
let restoreFinalizationSeq = 0;
let editSerial = 0;
let busyOpSeq = 0;
let activeBusyToken = 0;

export interface CheckpointErrorBanner {
  message: string;
  code?: string;
  category?: string;
  status?: number;
  remediation?: string;
}

export interface CheckpointVerificationWarning {
  checkpointId?: string | null;
  checkpointName: string;
  isRecovery?: boolean;
  projectId?: string | null;
  workspaceGeneration?: number | null;
  expectedDigest?: string | null;
  expectedUpdatedAt?: string | null;
  message: string;
  verification: CheckpointVerificationReport;
}

/**
 * Centralized backup eligibility rule: skipping the automatic pre-restore safety backup
 * is permitted ONLY when the active workspace has no local edits since checkpoint AND
 * passed verification (never bypass protection after an incomplete/unverified restore).
 */
export function canSkipCheckpointAutoBackup(state: {
  dirtySinceCheckpoint: boolean;
  verificationFailed: boolean;
}): boolean {
  return !state.dirtySinceCheckpoint && !state.verificationFailed;
}

export interface AutoFailurePromptState {
  actionLabel: string;
  reason: string;
  errorMessage: string;
  remediation?: string;
  code?: string;
  resolve: (proceed: boolean) => void;
}

export const PEER_LOCAL_BACKUP_STORAGE_KEY = 'fiberbrowser.peerReplacedLocalBackup';

export interface PreservedLocalPeerSnapshot {
  generation: number | null;
  savedAt: string;
  frontendState: Record<string, unknown>;
  /** Indivisible backend identity paired with `frontendState` at preservation time (R10-H04, R11-H09). */
  projectId?: string | null;
  previousCheckpointId?: string | null;
  /** True ONLY when `previousCheckpointId` is authoritatively verified to match `generation` (e.g. peer's safety backup). */
  previousBackendVerified?: boolean;
  storageWarning?: string | null;
}

function isValidPositiveGeneration(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1;
}

export function loadPreservedLocalWorkFromStorage(): PreservedLocalPeerSnapshot | null {
  try {
    const raw = sessionStorage.getItem(PEER_LOCAL_BACKUP_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const obj = parsed as Record<string, unknown>;
    if (!obj.frontendState || typeof obj.frontendState !== 'object' || Array.isArray(obj.frontendState)) return null;
    const generation = isValidPositiveGeneration(obj.generation) ? obj.generation : null;
    const projectId = typeof obj.projectId === 'string' && obj.projectId.trim() ? obj.projectId.trim() : null;
    const previousCheckpointId = typeof obj.previousCheckpointId === 'string' && obj.previousCheckpointId.trim() ? obj.previousCheckpointId.trim() : null;
    return {
      generation,
      savedAt: typeof obj.savedAt === 'string' ? obj.savedAt : new Date().toISOString(),
      frontendState: obj.frontendState as Record<string, unknown>,
      projectId,
      previousCheckpointId,
      // Require explicit boolean true AND valid positive integer generation AND explicit non-null
      // projectId + previousCheckpointId (R13-M02, R14-M01, R15-M08).
      previousBackendVerified:
        obj.previousBackendVerified === true
        && isValidPositiveGeneration(generation)
        && Boolean(projectId)
        && Boolean(previousCheckpointId),
      storageWarning: typeof obj.storageWarning === 'string' ? obj.storageWarning : null,
    };
  } catch {
    return null;
  }
}

export interface ExternalReplaceNotice {
  checkpointName: string;
  previousCheckpointId?: string | null;
  hadLocalChanges: boolean;
  preservedLocalSnapshot?: PreservedLocalPeerSnapshot | null;
}

interface CheckpointStoreState {
  drawerOpen: boolean;
  createFormOpen: boolean;
  compareOpen: boolean;
  settingsOpen: boolean;
  autoPromptHostMounted: boolean;
  launchDecisionPending: boolean;
  serverRecoveryOfferActive: boolean;
  serverRecoveryStatusUnknown: boolean;

  projectId: string | null;
  checkpoints: CheckpointRecord[];
  activeCheckpointId: string | null;
  previousCheckpointId: string | null;
  checkpointRevision: number;
  physicalBytes: number;
  limits: CheckpointLimits;
  recovery: CheckpointRecoveryRecord | null;

  loading: boolean;
  initialized: boolean;
  busy: 'saving' | 'restoring' | 'branching' | 'deleting' | 'updating' | 'settings' | null;
  busyMessage: string | null;
  error: CheckpointErrorBanner | null;

  dirtySinceCheckpoint: boolean;
  changeCountSinceCheckpoint: number;
  verificationFailed: boolean;
  lastVerificationWarning: CheckpointVerificationWarning | null;
  externalReplaceNotice: ExternalReplaceNotice | null;

  compareLeftId: string | null;
  compareRightId: string | null;
  comparison: CheckpointComparison | null;
  comparisonProjectId: string | null;
  comparing: boolean;

  autoFailurePrompt: AutoFailurePromptState | null;

  // Drawer & view controls
  openDrawer: () => void;
  closeDrawer: () => void;
  toggleDrawer: () => void;
  openSaveForm: () => void;
  closeSaveForm: () => void;
  openCompare: (leftId?: string, rightId?: string) => void;
  closeCompare: () => void;
  setComparePair: (leftId: string | null, rightId: string | null) => void;
  setSettingsOpen: (open: boolean) => void;
  setAutoPromptHostMounted: (mounted: boolean) => void;
  setLaunchDecisionPending: (pending: boolean) => void;
  setServerRecoveryOfferActive: (active: boolean) => void;
  setServerRecoveryStatusUnknown: (unknown: boolean) => void;
  setRecovery: (recovery: CheckpointRecoveryRecord | null) => void;
  clearError: () => void;
  dismissVerificationWarning: () => void;
  dismissExternalReplaceNotice: () => void;

  // Dirty tracking & external sync hooks
  noteLocalChange: () => void;
  noteRestored: (
    activeId: string | null,
    options?: {
      previousId?: string | null;
      verification?: CheckpointVerificationReport | null;
      checkpointName?: string | null;
      projectId?: string | null;
      workspaceGeneration?: number | null;
      isRecovery?: boolean;
      expectedDigest?: string | null;
      expectedUpdatedAt?: string | null;
    },
  ) => void;
  noteExternalReplacement: (info: {
    checkpointName?: string | null;
    previousCheckpointId?: string | null;
    preservedLocalSnapshot?: PreservedLocalPeerSnapshot | null;
    hadUnsavedLocalEdits?: boolean;
  }) => void;
  reconcilePreservedSnapshotBackend: (info: {
    previousGeneration?: number | null;
    previousProjectId?: string | null;
    safetyCheckpointId?: string | null;
    checkpointName?: string | null;
  }) => void;
  observeServerRevision: (rev: unknown, activeId?: unknown) => void;

  // Server operations
  refresh: () => Promise<void>;
  saveManual: (name: string, description?: string) => Promise<CheckpointRecord | null>;
  saveAutomatic: (options: {
    name: string;
    reason: string;
    actionLabel: string;
    waitForPending?: boolean;
    protectCheckpointId?: string;
    requireConsentOnFailure?: boolean;
  }) => Promise<{
    proceed: boolean;
    checkpointId: string | null;
    protectionToken?: string | null;
    projectId?: string | null;
    workspaceGeneration?: number | null;
  }>;
  restoreById: (
    checkpointId: string,
    options?: {
      skipAutoBackup?: boolean;
      pathMapping?: Record<string, string>;
      expectedProjectId?: string | null;
      preserveExternalNotice?: boolean;
    },
  ) => Promise<boolean>;
  branchFrom: (
    checkpointId: string,
    options?: { name?: string; description?: string; skipAutoBackup?: boolean },
  ) => Promise<CheckpointRecord | null>;
  renameById: (checkpointId: string, name: string, description?: string | null) => Promise<boolean>;
  togglePin: (checkpointId: string, pinned: boolean) => Promise<boolean>;
  deleteById: (checkpointId: string) => Promise<boolean>;
  runCompare: (leftId?: string | null, rightId?: string | null) => Promise<void>;
  updateLimits: (patch: Partial<CheckpointLimits>) => Promise<boolean>;
  openProjectById: (projectId: string) => Promise<boolean>;
  restoreRecoveryByProject: (
    projectId?: string,
    options?: {
      expectedDigest?: string | null;
      expectedUpdatedAt?: string | null;
      expectedGeneration?: number | null;
      requireEmptyWorkspace?: boolean;
      skipAutoBackup?: boolean;
    },
  ) => Promise<{ restored: boolean; verified: boolean }>;
  restorePreservedLocalWork: () => Promise<boolean>;
  resolveAutoFailurePrompt: (proceed: boolean) => void;
}

function toErrorBanner(err: unknown, fallback: string): CheckpointErrorBanner {
  if (err && typeof err === 'object') {
    const e = err as CheckpointApiError;
    return {
      message: e.message || fallback,
      code: e.code,
      category: e.category,
      status: e.status,
      remediation: e.remediation,
    };
  }
  return { message: String(err || fallback) };
}

function summarizeVerificationFailure(
  verification: CheckpointVerificationReport,
  checkpointName: string,
): string {
  const reasons: string[] = [];
  if (verification.timedOut) reasons.push('panels did not finish settling before timeout');
  if (verification.contactMapError) reasons.push(`contact map could not be restored (${verification.contactMapError})`);
  const rejected = verification.rejectedRefills ? Object.keys(verification.rejectedRefills) : [];
  if (rejected.length > 0) reasons.push(`${rejected.length} cluster refill map(s) could not be applied`);
  const mismatched = Object.values(verification.panels ?? {}).filter(p => !p.exactMatch);
  const missingPanels = mismatched.filter(p => p.missingPanel);
  const readDiffs = mismatched.filter(p => !p.missingPanel);
  if (missingPanels.length > 0) reasons.push(`${missingPanels.length} panel(s) did not mount`);
  if (readDiffs.length > 0) reasons.push(`${readDiffs.length} panel(s) displayed different reads or ordering`);
  const detail = reasons.length > 0 ? reasons.join('; ') : 'displayed reads could not be verified';
  return `Restored "${checkpointName}" on the server, but browser verification failed (${detail}).`;
}

export const useCheckpointStore = create<CheckpointStoreState>((set, get) => ({
  drawerOpen: false,
  createFormOpen: false,
  compareOpen: false,
  settingsOpen: false,
  autoPromptHostMounted: false,
  launchDecisionPending: false,
  serverRecoveryOfferActive: false,
  serverRecoveryStatusUnknown: false,

  projectId: null,
  checkpoints: [],
  activeCheckpointId: null,
  previousCheckpointId: null,
  checkpointRevision: 0,
  physicalBytes: 0,
  limits: { ...DEFAULT_CHECKPOINT_LIMITS },
  recovery: null,

  loading: false,
  initialized: false,
  busy: null,
  busyMessage: null,
  error: null,

  dirtySinceCheckpoint: false,
  changeCountSinceCheckpoint: 0,
  verificationFailed: false,
  lastVerificationWarning: null,
  externalReplaceNotice: null,

  compareLeftId: null,
  compareRightId: null,
  comparison: null,
  comparisonProjectId: null,
  comparing: false,

  autoFailurePrompt: null,

  openDrawer: () => {
    if (!checkpointsEnabledHere()) return;
    set({ drawerOpen: true, error: null });
    void get().refresh();
  },
  closeDrawer: () => set({ drawerOpen: false, createFormOpen: false, settingsOpen: false }),
  toggleDrawer: () => {
    if (!checkpointsEnabledHere()) return;
    const next = !get().drawerOpen;
    if (next) {
      set({ drawerOpen: true, error: null });
      void get().refresh();
    } else {
      set({ drawerOpen: false, createFormOpen: false, settingsOpen: false });
    }
  },
  openSaveForm: () => {
    if (!checkpointsEnabledHere()) return;
    set({ drawerOpen: true, createFormOpen: true, compareOpen: false, settingsOpen: false, error: null });
    if (!get().initialized) void get().refresh();
  },
  closeSaveForm: () => set({ createFormOpen: false }),
  openCompare: (leftId, rightId) => {
    if (!checkpointsEnabledHere()) return;
    const list = get().checkpoints;
    const resolvedLeft = leftId ?? get().compareLeftId ?? list[0]?.id ?? null;
    const resolvedRight =
      rightId
      ?? (get().compareRightId && get().compareRightId !== resolvedLeft ? get().compareRightId : null)
      ?? list.find(c => c.id !== resolvedLeft)?.id
      ?? resolvedLeft;
    set({
      drawerOpen: true,
      compareOpen: true,
      createFormOpen: false,
      settingsOpen: false,
      compareLeftId: resolvedLeft,
      compareRightId: resolvedRight,
      error: null,
    });
    if (resolvedLeft && resolvedRight) {
      void get().runCompare(resolvedLeft, resolvedRight);
    }
  },
  closeCompare: () => set({ compareOpen: false, comparison: null, comparisonProjectId: null }),
  setComparePair: (leftId, rightId) => {
    compareRequestSeq += 1;
    set({ compareLeftId: leftId, compareRightId: rightId, comparison: null, comparisonProjectId: null });
    if (leftId && rightId) void get().runCompare(leftId, rightId);
  },
  setSettingsOpen: (open) => set({ settingsOpen: open, ...(open ? { createFormOpen: false, compareOpen: false } : {}) }),
  setAutoPromptHostMounted: (mounted) => set({ autoPromptHostMounted: mounted }),
  setLaunchDecisionPending: (pending) => set({ launchDecisionPending: pending }),
  setServerRecoveryOfferActive: (active) => set({ serverRecoveryOfferActive: active }),
  setServerRecoveryStatusUnknown: (unknown) => set({ serverRecoveryStatusUnknown: unknown }),
  setRecovery: (recovery) => set({ recovery }),
  clearError: () => set({ error: null }),
  // Dismissing the banner hides the visual alert while preserving `verificationFailed: true`
  // so unverified workspaces remain protected until a verified restore/branch/manual save succeeds.
  dismissVerificationWarning: () => set({ lastVerificationWarning: null }),
  dismissExternalReplaceNotice: () => set({ externalReplaceNotice: null }),

  noteLocalChange: () => {
    editSerial += 1;
    set(s => ({
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: s.changeCountSinceCheckpoint + 1,
    }));
  },

  noteRestored: (activeId, options) => {
    restoreFinalizationSeq += 1;
    const ver = options?.verification;
    const failed = Boolean(ver && ver.verified === false);
    const cpName = options?.checkpointName || activeId || 'checkpoint';
    set(s => {
      const prevWarn = s.lastVerificationWarning;
      // Inherit previous recovery retry metadata ONLY when project, generation, and
      // timestamp all match the exact same recovery operation (H8, H06).
      const sameRecoveryOp = Boolean(
        prevWarn?.isRecovery
        && options?.isRecovery !== false
        && (options?.isRecovery === true || activeId === null || activeId === prevWarn.checkpointId)
        && (!options?.projectId || !prevWarn.projectId || options.projectId === prevWarn.projectId)
        && (
          options?.workspaceGeneration == null
          || prevWarn.workspaceGeneration == null
          || options.workspaceGeneration === prevWarn.workspaceGeneration
        )
        && (
          !options?.expectedUpdatedAt
          || !prevWarn.expectedUpdatedAt
          || options.expectedUpdatedAt === prevWarn.expectedUpdatedAt
        ),
      );
      const preserveRecovery = Boolean(options?.isRecovery || sameRecoveryOp);
      const effectiveProjectId =
        options?.projectId
        ?? (sameRecoveryOp ? prevWarn?.projectId : null)
        ?? s.projectId
        ?? null;
      const effectiveGen =
        options?.workspaceGeneration
        ?? (sameRecoveryOp ? prevWarn?.workspaceGeneration : null)
        ?? null;
      return {
        activeCheckpointId: activeId,
        previousCheckpointId: options?.previousId !== undefined ? options.previousId : s.previousCheckpointId,
        dirtySinceCheckpoint: false,
        changeCountSinceCheckpoint: 0,
        verificationFailed: failed,
        lastVerificationWarning: failed && ver
          ? {
              checkpointId: activeId,
              checkpointName: preserveRecovery
                ? (options?.checkpointName || (sameRecoveryOp ? prevWarn?.checkpointName : null) || 'Recovered workspace')
                : cpName,
              ...(preserveRecovery ? { isRecovery: true } : {}),
              projectId: effectiveProjectId,
              workspaceGeneration: effectiveGen,
              ...(preserveRecovery
                ? {
                    expectedDigest: options?.expectedDigest ?? (sameRecoveryOp ? prevWarn?.expectedDigest : null) ?? null,
                    expectedUpdatedAt: options?.expectedUpdatedAt ?? (sameRecoveryOp ? prevWarn?.expectedUpdatedAt : null) ?? null,
                  }
                : {}),
              message: summarizeVerificationFailure(ver, cpName),
              verification: ver,
            }
          : null,
        error: null,
      };
    });
  },

  noteExternalReplacement: ({
    checkpointName,
    previousCheckpointId,
    preservedLocalSnapshot,
    hadUnsavedLocalEdits,
  }: {
    checkpointName?: string | null;
    previousCheckpointId?: string | null;
    preservedLocalSnapshot?: PreservedLocalPeerSnapshot | null;
    hadUnsavedLocalEdits?: boolean;
  }) => {
    const prev = get().externalReplaceNotice;
    const hadLocalChanges = Boolean(
      hadUnsavedLocalEdits
      || (get().dirtySinceCheckpoint && get().changeCountSinceCheckpoint > 0)
      || prev?.hadLocalChanges,
    );
    // Keep preservedLocalSnapshot strictly paired with its OWN projectId & previousCheckpointId (R10-H04, R12-H07, R14-M01):
    // NEVER fill in the current project when predecessor projectId is unknown/null!
    const keptSnapshot: PreservedLocalPeerSnapshot | null = preservedLocalSnapshot
      ? {
          ...preservedLocalSnapshot,
          generation: isValidPositiveGeneration(preservedLocalSnapshot.generation) ? preservedLocalSnapshot.generation : null,
          projectId: preservedLocalSnapshot.projectId ?? null,
          previousCheckpointId: preservedLocalSnapshot.previousCheckpointId ?? null,
          previousBackendVerified:
            preservedLocalSnapshot.previousBackendVerified === true
            && isValidPositiveGeneration(preservedLocalSnapshot.generation)
            && Boolean(preservedLocalSnapshot.projectId)
            && Boolean(preservedLocalSnapshot.previousCheckpointId),
        }
      : (prev?.preservedLocalSnapshot ?? null);
    set({
      externalReplaceNotice: {
        checkpointName: checkpointName || prev?.checkpointName || 'another checkpoint',
        previousCheckpointId: previousCheckpointId ?? prev?.previousCheckpointId ?? null,
        hadLocalChanges,
        preservedLocalSnapshot: keptSnapshot,
      },
      dirtySinceCheckpoint: false,
      changeCountSinceCheckpoint: 0,
    });
  },

  reconcilePreservedSnapshotBackend: ({
    previousGeneration,
    previousProjectId,
    safetyCheckpointId,
    checkpointName,
  }: {
    previousGeneration?: number | null;
    previousProjectId?: string | null;
    safetyCheckpointId?: string | null;
    checkpointName?: string | null;
  }) => {
    const prev = get().externalReplaceNotice;
    if (!prev) return;
    const snap = prev.preservedLocalSnapshot;
    if (!snap) {
      if (safetyCheckpointId || checkpointName) {
        set({
          externalReplaceNotice: {
            ...prev,
            checkpointName: checkpointName || prev.checkpointName,
            previousCheckpointId: safetyCheckpointId ?? prev.previousCheckpointId ?? null,
          },
        });
      }
      return;
    }
    const genMatches =
      isValidPositiveGeneration(previousGeneration)
      && isValidPositiveGeneration(snap.generation)
      && snap.generation === previousGeneration;
    // Require explicit non-null equality of BOTH predecessor generation and project identity (R13-M02).
    const projMatches =
      Boolean(previousProjectId)
      && Boolean(snap.projectId)
      && snap.projectId === previousProjectId;
    if (safetyCheckpointId && genMatches && projMatches && snap.previousBackendVerified !== true) {
      const updatedSnap: PreservedLocalPeerSnapshot = {
        ...snap,
        projectId: snap.projectId ?? previousProjectId ?? null,
        previousCheckpointId: safetyCheckpointId,
        previousBackendVerified: true,
      };
      try {
        sessionStorage.setItem(PEER_LOCAL_BACKUP_STORAGE_KEY, JSON.stringify(updatedSnap));
      } catch { /* ignore */ }
      set({
        externalReplaceNotice: {
          ...prev,
          checkpointName: checkpointName || prev.checkpointName,
          previousCheckpointId: safetyCheckpointId,
          preservedLocalSnapshot: updatedSnap,
        },
      });
    }
  },

  observeServerRevision: (rev, activeId) => {
    if (!checkpointsEnabledHere()) return;
    if (typeof rev !== 'number' || !Number.isFinite(rev)) return;
    const state = get();
    const activeChanged = activeId !== undefined && (activeId || null) !== state.activeCheckpointId;
    if (!state.initialized || rev > state.checkpointRevision || activeChanged) {
      void state.refresh();
    }
  },

  refresh: async () => {
    if (!checkpointsEnabledHere()) return;
    const seq = ++refreshRequestSeq;
    set({ loading: true });
    try {
      const res = await listCheckpoints();
      if (seq !== refreshRequestSeq) return;
      const prevProjectId = get().projectId;
      const projectChanged = res.project_id !== prevProjectId;
      if (projectChanged) {
        compareRequestSeq += 1;
      }
      set({
        projectId: res.project_id,
        checkpoints: res.checkpoints ?? [],
        activeCheckpointId: res.active_checkpoint_id ?? null,
        checkpointRevision: Number(res.checkpoint_revision ?? 0),
        physicalBytes: Number(res.physical_bytes ?? 0),
        limits: res.limits ?? get().limits,
        recovery: res.recovery ?? null,
        ...(projectChanged
          ? {
              compareLeftId: null,
              compareRightId: null,
              comparison: null,
              comparisonProjectId: null,
              comparing: false,
            }
          : {}),
        loading: false,
        initialized: true,
      });
    } catch (err) {
      if (seq !== refreshRequestSeq) return;
      const errCode = (err as { code?: string; status?: number } | null)?.code;
      // Retry transiently gated list reads while a branch/v3 publication completes (R12-M02).
      if (errCode === 'publication_in_progress') {
        set({ loading: false });
        setTimeout(() => { void get().refresh(); }, 120);
        return;
      }
      set({ loading: false, initialized: true });
    }
  },

  saveManual: async (name, description) => {
    if (!checkpointsEnabledHere()) return null;
    const myBusyToken = ++busyOpSeq;
    activeBusyToken = myBusyToken;
    const initProject = get().projectId;
    const initOpSeq = restoreFinalizationSeq;
    const editAtStart = editSerial;
    set({ busy: 'saving', busyMessage: 'Waiting for pending refills and saving checkpoint…', error: null });
    try {
      const res = await createCheckpoint(name, {
        description,
        kind: 'manual',
        expectedProjectId: initProject,
        waitForPending: true,
        autoThumbnail: true,
      });
      const expectedFinalProjectId = res.checkpoint.project_id ?? initProject ?? null;
      await get().refresh();
      // Guard save finalization against workspace replacement, project switch, or concurrent restore (H05).
      const latestObsAfter = getObservedWorkspaceGeneration();
      const curProjAfter = get().projectId;
      if (
        initOpSeq !== restoreFinalizationSeq
        || (typeof latestObsAfter === 'number' && typeof res.workspace_generation === 'number' && res.workspace_generation < latestObsAfter)
        || (expectedFinalProjectId !== null && curProjAfter !== null && curProjAfter !== expectedFinalProjectId)
      ) {
        return null;
      }
      const editedDuringSave = editSerial !== editAtStart;
      // Preserve newer authoritative metadata if refresh observed a higher revision or deleted/replaced
      // the just-saved checkpoint (R8-M08).
      const afterRefresh = get();
      const createdRev = typeof res.checkpoint_revision === 'number' ? res.checkpoint_revision : null;
      const supersededByNewerRevision =
        (createdRev !== null && afterRefresh.checkpointRevision > createdRev)
        || (afterRefresh.checkpoints.length > 0 && !afterRefresh.checkpoints.some(c => c.id === res.checkpoint.id));
      if (supersededByNewerRevision) {
        set(s => ({
          createFormOpen: false,
          dirtySinceCheckpoint: editedDuringSave ? true : s.dirtySinceCheckpoint,
          changeCountSinceCheckpoint: editedDuringSave ? Math.max(1, s.changeCountSinceCheckpoint) : s.changeCountSinceCheckpoint,
          error: null,
        }));
        return res.checkpoint;
      }
      set(s => ({
        activeCheckpointId: res.checkpoint.id,
        createFormOpen: false,
        dirtySinceCheckpoint: editedDuringSave ? true : false,
        changeCountSinceCheckpoint: editedDuringSave ? Math.max(1, s.changeCountSinceCheckpoint) : 0,
        verificationFailed: false,
        lastVerificationWarning: null,
        error: null,
      }));
      broadcastCheckpointListChanged({
        checkpointRevision: res.checkpoint_revision,
        activeCheckpointId: res.checkpoint.id,
        projectId: res.checkpoint.project_id,
      });
      return res.checkpoint;
    } catch (err) {
      if (initOpSeq === restoreFinalizationSeq) {
        set({ error: toErrorBanner(err, 'Could not save checkpoint') });
      }
      return null;
    } finally {
      if (activeBusyToken === myBusyToken) {
        set({ busy: null, busyMessage: null });
      }
    }
  },

  saveAutomatic: async ({
    name,
    reason,
    actionLabel,
    waitForPending = true,
    protectCheckpointId,
  }) => {
    if (!checkpointsEnabledHere()) return { proceed: true, checkpointId: null };
    const browserState = useBrowserStore.getState();
    const curState = get();
    // Apply the unified safety predicate consistently: protectable work, dirty edits, OR unverified state (R13-M01)!
    if (!workspaceHasProtectableWork(browserState) && !curState.dirtySinceCheckpoint && !curState.verificationFailed) {
      return { proceed: true, checkpointId: null };
    }
    // Always consult the authoritative server store rather than short-circuiting on cached limits
    // (another tab or Python may have re-enabled automatic checkpoints since our last refresh).

    try {
      const res = await createCheckpoint(name, {
        kind: 'automatic',
        reason,
        deduplicate: true,
        protectCheckpointId,
        expectedProjectId: get().projectId,
        waitForPending,
        timeoutMs: 15_000,
        autoThumbnail: true,
      });
      // Synchronously record the newly attached project identity BEFORE async refresh settles
      // so cold-init callers immediately bind X-FiberBrowser-Project-Id (R5-4).
      if (res.checkpoint?.project_id && get().projectId === null) {
        set({ projectId: res.checkpoint.project_id });
      }
      void get().refresh();
      broadcastCheckpointListChanged({
        checkpointRevision: res.checkpoint_revision,
        activeCheckpointId: get().activeCheckpointId,
        projectId: res.checkpoint.project_id,
      });
      return {
        proceed: true,
        checkpointId: res.checkpoint.id,
        protectionToken: res.protection_token ?? null,
        projectId: res.checkpoint.project_id ?? null,
        workspaceGeneration: typeof res.workspace_generation === 'number' ? res.workspace_generation : null,
      };
    } catch (err) {
      const banner = toErrorBanner(err, 'Automatic safety checkpoint failed');
      // Classify explicit stale workspace/project/reference/lab conflicts FIRST — NEVER treat
      // every HTTP 409 as a stale conflict because Phase 3 and storage refusals also use HTTP 409!
      if (banner.code && STALE_CONFLICT_CODES.has(banner.code)) {
        set({ error: banner });
        return { proceed: false, checkpointId: null };
      }
      // Design §8.5 / R8-H09: ONLY deliberate user/mode opt-outs (`auto_checkpoints_disabled`,
      // `checkpoints_unavailable_in_mode`) skip silently. Every other safety-capture refusal or
      // failure (unsupported sources/meta-locus, incomplete consensus export, active jobs, quota,
      // unsettled capture, network errors) MUST pause and obtain explicit user consent via the
      // autoFailurePrompt (or fail closed when dirty/unverified and no prompt host is mounted).
      if (banner.code && EXPLICIT_OPT_OUT_CODES.has(banner.code)) {
        return { proceed: true, checkpointId: null };
      }
      if (!get().autoPromptHostMounted) {
        set({ error: banner });
        return { proceed: false, checkpointId: null };
      }
      // Pause destructive action and ask user to cancel (and free storage) or explicitly proceed without protection.
      const proceed = await new Promise<boolean>(resolve => {
        const prev = get().autoFailurePrompt;
        if (prev) prev.resolve(false);
        set({
          autoFailurePrompt: {
            actionLabel,
            reason,
            errorMessage: banner.message,
            remediation: banner.remediation,
            code: banner.code,
            resolve,
          },
        });
      });
      return { proceed, checkpointId: null };
    }
  },

  restorePreservedLocalWork: async () => {
    const originalNotice = get().externalReplaceNotice;
    const snap = originalNotice?.preservedLocalSnapshot ?? loadPreservedLocalWorkFromStorage();
    if (!snap) return false;
    // Always use the snapshot's OWN indivisible backendCheckpointId, valid positive predecessor generation,
    // & non-null projectId AND require explicit `previousBackendVerified === true` (R10-H04, R11-H09, R13-M02, R14-M01, R15-M08)!
    const backendId = snap.previousCheckpointId ?? null;
    const snapProjectId = snap.projectId ?? null;
    if (!backendId || !snapProjectId || !isValidPositiveGeneration(snap.generation) || snap.previousBackendVerified !== true) {
      set({
        error: {
          code: 'peer_backend_unrecoverable',
          message: 'The peer window replaced the shared workspace without a verified matching safety checkpoint and project identity for this generation, so prior backend state cannot be paired automatically with local UI edits.',
          remediation: 'Open the Checkpoints drawer to choose an explicit checkpoint to restore.',
        },
      });
      return false;
    }
    const curProjectId = get().projectId;
    if (curProjectId && snapProjectId !== curProjectId) {
      set({
        error: {
          code: 'peer_project_mismatch',
          message: 'The preserved local edits belong to a different checkpoint project than the currently attached project.',
          remediation: 'Open the original checkpoint project before restoring those local edits.',
        },
      });
      return false;
    }
    const keepNoticePayload: ExternalReplaceNotice = {
      checkpointName: originalNotice?.checkpointName || 'a peer window replacement',
      previousCheckpointId: backendId,
      hadLocalChanges: true,
      preservedLocalSnapshot: snap,
    };
    let ok = false;
    try {
      // R14-H13: Preserve externalReplaceNotice across backend restore & local verification so an
      // in-memory-only backup (when sessionStorage is unavailable) is NEVER discarded before full verification!
      ok = await get().restoreById(backendId, {
        skipAutoBackup: false,
        expectedProjectId: snapProjectId,
        preserveExternalNotice: true,
      });
    } catch (err) {
      set({
        externalReplaceNotice: keepNoticePayload,
        verificationFailed: true,
        error: toErrorBanner(err, 'Could not restore preserved local work'),
      });
      return false;
    }
    if (!ok) {
      set({ externalReplaceNotice: keepNoticePayload });
      return false;
    }
    // Preserve reconstructed backend datasets, reference, and overlays when layering the saved local frontend edits on top (R10-H04)!
    const restoredLive = useBrowserStore.getState();
    const fe = snap.frontendState;
    const vp = fe && typeof fe.chrom === 'string' && typeof fe.start === 'number' && typeof fe.end === 'number'
      ? { chrom: fe.chrom, start: fe.start, end: fe.end }
      : { chrom: restoredLive.chrom, start: restoredLive.start, end: restoredLive.end };
    let applied: ReturnType<typeof applyImportedState>;
    try {
      applied = applyImportedState(
        {
          datasets: restoredLive.datasets,
          overlays: restoredLive.modificationOverlays,
          has_fasta: restoredLive.hasFasta,
          fasta_path: restoredLive.fastaPath,
          current_genome: restoredLive.currentGenome,
          frontend: fe,
          viewport: vp,
        },
        { checkpointMode: true },
      );
    } catch (err) {
      set({
        externalReplaceNotice: keepNoticePayload,
        verificationFailed: true,
        dirtySinceCheckpoint: true,
        changeCountSinceCheckpoint: Math.max(1, get().changeCountSinceCheckpoint),
        error: {
          code: 'peer_local_hydration_incomplete',
          message: `Preserved local edits failed to reapply (${err instanceof Error ? err.message : String(err)}). Your backup has been retained.`,
          remediation: 'Review the restored workspace or retry recovering your preserved edits before dismissing the notice.',
        },
      });
      return false;
    }
    // Inspect the COMPLETE hydration result: if ANY saved local refill or notebook filter failed,
    // retain BOTH sessionStorage AND in-memory externalReplaceNotice backup intact (R13-H18, R14-H13)!
    const rejectedRefills = applied?.rejectedRefills && Object.keys(applied.rejectedRefills).length > 0
      ? applied.rejectedRefills
      : null;
    const malformedFields = applied?.malformedFields && applied.malformedFields.length > 0
      ? applied.malformedFields
      : null;
    if (rejectedRefills || malformedFields) {
      const reasons: string[] = [];
      if (rejectedRefills) {
        reasons.push(`cluster refill(s) could not be reapplied (${Object.keys(rejectedRefills).join(', ')})`);
      }
      if (malformedFields) {
        reasons.push(`invalid local state field(s): ${malformedFields.join(', ')}`);
      }
      set({
        externalReplaceNotice: keepNoticePayload,
        verificationFailed: true,
        dirtySinceCheckpoint: true,
        changeCountSinceCheckpoint: Math.max(1, get().changeCountSinceCheckpoint),
        error: {
          code: 'peer_local_hydration_incomplete',
          message: `Preserved local edits were only partially reapplied (${reasons.join('; ')}). Your local backup was preserved.`,
          remediation: 'Review the restored workspace or retry recovering your preserved edits before dismissing the notice.',
        },
      });
      return false;
    }
    try {
      sessionStorage.removeItem(PEER_LOCAL_BACKUP_STORAGE_KEY);
    } catch { /* ignore */ }
    set({
      externalReplaceNotice: null,
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: Math.max(1, get().changeCountSinceCheckpoint),
      error: null,
    });
    return true;
  },

  resolveAutoFailurePrompt: (proceed) => {
    const prompt = get().autoFailurePrompt;
    set({ autoFailurePrompt: null });
    prompt?.resolve(proceed);
  },

  restoreById: async (checkpointId, options = {}) => {
    if (!checkpointsEnabledHere()) return false;
    const target = get().checkpoints.find(c => c.id === checkpointId);
    const targetName = target?.name ?? checkpointId;
    const originatingGen = getWorkspaceGeneration();
    const originatingProjectId = get().projectId;

    // Enforce originating project identity before taking any safety backup or restoring (R4-4).
    if (
      options.expectedProjectId
      && originatingProjectId !== null
      && originatingProjectId !== options.expectedProjectId
    ) {
      set({
        error: {
          code: 'project_switched',
          message: `Checkpoint "${targetName}" belongs to project ${options.expectedProjectId}, not the currently open project (${originatingProjectId}). Switch back to that project before retrying.`,
        },
      });
      return false;
    }
    let boundProjectId = options.expectedProjectId ?? originatingProjectId;
    let boundGeneration: number | null = originatingGen;

    let backupId: string | null = null;
    let protectionToken: string | null = null;
    const isDirtyOrUnverified = !canSkipCheckpointAutoBackup(get());
    const allowSkipBackup = Boolean(options.skipAutoBackup) && !isDirtyOrUnverified;
    // Use common safety predicate: dirty OR unverified work triggers safety backup even outside
    // the explicit protectable-work inventory (R12-H11).
    if (!allowSkipBackup && (workspaceHasProtectableWork(useBrowserStore.getState()) || isDirtyOrUnverified)) {
      set({ busy: 'restoring', busyMessage: 'Saving automatic safety checkpoint…', error: null });
      const guard = await get().saveAutomatic({
        name: `Before restoring ${targetName}`,
        reason: 'before_restore',
        actionLabel: `restore "${targetName}"`,
        waitForPending: true,
        protectCheckpointId: checkpointId,
        requireConsentOnFailure: isDirtyOrUnverified,
      });
      if (!guard.proceed) {
        if (guard.protectionToken) void releaseProtectionToken(guard.protectionToken, guard.projectId ?? boundProjectId);
        set({ busy: null, busyMessage: null });
        return false;
      }
      backupId = guard.checkpointId;
      protectionToken = guard.protectionToken ?? null;
      if (!boundProjectId && guard.projectId) boundProjectId = guard.projectId;
      if (boundGeneration === null && typeof guard.workspaceGeneration === 'number') {
        boundGeneration = guard.workspaceGeneration;
      }
      const genAfter = getWorkspaceGeneration();
      const projAfter = get().projectId;
      if (
        (boundGeneration !== null && genAfter !== null && genAfter !== boundGeneration)
        || (boundProjectId !== null && projAfter !== null && projAfter !== boundProjectId)
      ) {
        // Release acquired protection token before returning on cancellation (R12-M04)!
        if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
        set({
          busy: null,
          busyMessage: null,
          error: {
            code: 'workspace_replaced',
            message: 'Workspace or project changed while preparing the safety backup; restore cancelled.',
          },
        });
        return false;
      }
    }

    const myBusyToken = ++busyOpSeq;
    activeBusyToken = myBusyToken;
    set({ busy: 'restoring', busyMessage: `Restoring "${targetName}"…`, error: null });
    const opSeq = ++restoreFinalizationSeq;
    try {
      const res = await restoreCheckpoint(checkpointId, {
        pathMapping: options.pathMapping,
        expectedGeneration: boundGeneration ?? undefined,
        expectedProjectId: boundProjectId,
        protectionToken: protectionToken ?? undefined,
        verifyDisplayedReads: true,
      });
      if (!res.success || res.stale) {
        if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
        await get().refresh();
        if (opSeq === restoreFinalizationSeq) {
          set({
            error: {
              code: 'workspace_replaced',
              message: 'A newer workspace change superseded this restore.',
            },
          });
        }
        return false;
      }
      const editAfterHydration = editSerial;
      const expectedFinalProjectId = res.checkpoint.project_id ?? boundProjectId ?? null;
      await get().refresh();
      // Revalidate generation, project identity, and op sequence after awaited refresh (R6-3, H05).
      const latestObsAfterRefresh = getObservedWorkspaceGeneration();
      const curProjAfterRefresh = get().projectId;
      if (
        opSeq !== restoreFinalizationSeq
        || (typeof latestObsAfterRefresh === 'number' && typeof res.workspace_generation === 'number' && res.workspace_generation < latestObsAfterRefresh)
        || (expectedFinalProjectId !== null && curProjAfterRefresh !== null && curProjAfterRefresh !== expectedFinalProjectId)
      ) {
        return false;
      }
      const verified = res.verification?.verified !== false;
      const editedDuringRefresh = editSerial !== editAfterHydration;
      set(s => ({
        activeCheckpointId: res.checkpoint.id,
        previousCheckpointId: (backupId && backupId !== res.checkpoint.id) ? backupId : s.previousCheckpointId,
        dirtySinceCheckpoint: editedDuringRefresh ? true : false,
        changeCountSinceCheckpoint: editedDuringRefresh ? Math.max(1, s.changeCountSinceCheckpoint) : 0,
        verificationFailed: !verified,
        lastVerificationWarning: !verified && res.verification
          ? {
              checkpointId: res.checkpoint.id,
              checkpointName: res.checkpoint.name,
              projectId: res.checkpoint.project_id ?? boundProjectId ?? s.projectId ?? null,
              workspaceGeneration: res.workspace_generation,
              message: summarizeVerificationFailure(res.verification, res.checkpoint.name),
              verification: res.verification,
            }
          : null,
        externalReplaceNotice: options.preserveExternalNotice ? s.externalReplaceNotice : null,
        error: null,
      }));
      broadcastWorkspaceReplaced({
        workspaceGeneration: res.workspace_generation,
        checkpointRevision: get().checkpointRevision,
        activeCheckpointId: res.checkpoint.id,
        checkpointName: res.checkpoint.name,
        previousCheckpointId: backupId,
        previousGeneration: boundGeneration,
        previousProjectId: boundProjectId,
      });
      return verified;
    } catch (err) {
      // R15-M09: Release safety protection reservation on browser transport/terminal failure
      // (server refuses releasing tokens actively owned by a running server op_id).
      if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
      if (opSeq === restoreFinalizationSeq) {
        set({ error: toErrorBanner(err, `Could not restore "${targetName}"`) });
      }
      return false;
    } finally {
      // Always release busy for this operation's own token (prevents stuck busy after joined hydration) (M08).
      if (activeBusyToken === myBusyToken) {
        set({ busy: null, busyMessage: null });
      }
    }
  },

  branchFrom: async (checkpointId, options = {}) => {
    if (!checkpointsEnabledHere()) return null;
    const target = get().checkpoints.find(c => c.id === checkpointId);
    const targetName = target?.name ?? checkpointId;
    const branchName = (options.name ?? '').trim() || `Branch of ${targetName}`;
    const originatingGen = getWorkspaceGeneration();
    const originatingProjectId = get().projectId;

    let boundProjectId = originatingProjectId;
    let boundGeneration: number | null = originatingGen;

    let backupId: string | null = null;
    let protectionToken: string | null = null;
    const isDirtyOrUnverified = !canSkipCheckpointAutoBackup(get());
    const allowSkipBackup = Boolean(options.skipAutoBackup) && !isDirtyOrUnverified;
    // Use common safety predicate: dirty OR unverified work triggers safety backup even outside
    // the explicit protectable-work inventory (R12-H11).
    if (!allowSkipBackup && (workspaceHasProtectableWork(useBrowserStore.getState()) || isDirtyOrUnverified)) {
      set({ busy: 'branching', busyMessage: 'Saving automatic safety checkpoint…', error: null });
      const guard = await get().saveAutomatic({
        name: `Before branching ${targetName}`,
        reason: 'before_branch',
        actionLabel: `branch from "${targetName}"`,
        waitForPending: true,
        protectCheckpointId: checkpointId,
        requireConsentOnFailure: isDirtyOrUnverified,
      });
      if (!guard.proceed) {
        if (guard.protectionToken) void releaseProtectionToken(guard.protectionToken, guard.projectId ?? boundProjectId);
        set({ busy: null, busyMessage: null });
        return null;
      }
      backupId = guard.checkpointId;
      protectionToken = guard.protectionToken ?? null;
      if (!boundProjectId && guard.projectId) boundProjectId = guard.projectId;
      if (boundGeneration === null && typeof guard.workspaceGeneration === 'number') {
        boundGeneration = guard.workspaceGeneration;
      }
      const genAfter = getWorkspaceGeneration();
      const projAfter = get().projectId;
      if (
        (boundGeneration !== null && genAfter !== null && genAfter !== boundGeneration)
        || (boundProjectId !== null && projAfter !== null && projAfter !== boundProjectId)
      ) {
        // Release acquired protection token before returning on cancellation (R12-M04)!
        if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
        set({
          busy: null,
          busyMessage: null,
          error: {
            code: 'workspace_replaced',
            message: 'Workspace or project changed while preparing the safety backup; branch cancelled.',
          },
        });
        return null;
      }
    }

    const myBusyToken = ++busyOpSeq;
    activeBusyToken = myBusyToken;
    set({ busy: 'branching', busyMessage: `Branching "${branchName}"…`, error: null });
    const opSeq = ++restoreFinalizationSeq;
    try {
      const res = await branchCheckpoint(checkpointId, {
        name: branchName,
        description: options.description,
        expectedGeneration: boundGeneration ?? undefined,
        expectedProjectId: boundProjectId,
        protectionToken: protectionToken ?? undefined,
        verifyDisplayedReads: true,
      });
      if (!res.success || res.stale) {
        if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
        await get().refresh();
        if (opSeq === restoreFinalizationSeq) {
          set({
            error: {
              code: 'workspace_replaced',
              message: 'A newer workspace change superseded this branch.',
            },
          });
        }
        return null;
      }
      const editAfterHydration = editSerial;
      const expectedFinalProjectId = res.checkpoint.project_id ?? originatingProjectId ?? null;
      await get().refresh();
      const latestObsAfterRefresh = getObservedWorkspaceGeneration();
      const curProjAfterRefresh = get().projectId;
      if (
        opSeq !== restoreFinalizationSeq
        || (typeof latestObsAfterRefresh === 'number' && typeof res.workspace_generation === 'number' && res.workspace_generation < latestObsAfterRefresh)
        || (expectedFinalProjectId !== null && curProjAfterRefresh !== null && curProjAfterRefresh !== expectedFinalProjectId)
      ) {
        return null;
      }
      const verified = res.verification?.verified !== false;
      const editedDuringRefresh = editSerial !== editAfterHydration;
      set(s => ({
        activeCheckpointId: res.checkpoint.id,
        previousCheckpointId: (backupId && backupId !== res.checkpoint.id) ? backupId : s.previousCheckpointId,
        dirtySinceCheckpoint: editedDuringRefresh ? true : false,
        changeCountSinceCheckpoint: editedDuringRefresh ? Math.max(1, s.changeCountSinceCheckpoint) : 0,
        verificationFailed: !verified,
        lastVerificationWarning: !verified && res.verification
          ? {
              checkpointId: res.checkpoint.id,
              checkpointName: res.checkpoint.name,
              projectId: res.checkpoint.project_id ?? originatingProjectId ?? s.projectId ?? null,
              workspaceGeneration: res.workspace_generation,
              message: summarizeVerificationFailure(res.verification, res.checkpoint.name),
              verification: res.verification,
            }
          : null,
        externalReplaceNotice: null,
        error: null,
      }));
      broadcastWorkspaceReplaced({
        workspaceGeneration: res.workspace_generation,
        checkpointRevision: get().checkpointRevision,
        activeCheckpointId: res.checkpoint.id,
        checkpointName: res.checkpoint.name,
        previousCheckpointId: backupId,
        previousGeneration: originatingGen,
        previousProjectId: originatingProjectId,
      });
      return res.checkpoint;
    } catch (err) {
      // R15-M09: Best-effort project-bound release of safety reservation on browser transport failure.
      if (protectionToken) void releaseProtectionToken(protectionToken, boundProjectId);
      if (opSeq === restoreFinalizationSeq) {
        set({ error: toErrorBanner(err, `Could not branch from "${targetName}"`) });
      }
      return null;
    } finally {
      if (activeBusyToken === myBusyToken) {
        set({ busy: null, busyMessage: null });
      }
    }
  },

  renameById: async (checkpointId, name, description) => {
    set({ busy: 'updating', busyMessage: 'Updating checkpoint…', error: null });
    try {
      const res = await updateCheckpoint(checkpointId, {
        name,
        ...(description !== undefined ? { description } : {}),
        expectedProjectId: get().projectId,
      });
      set(s => ({
        checkpoints: s.checkpoints.map(c => (c.id === checkpointId ? res.checkpoint : c)),
        checkpointRevision: res.checkpoint_revision,
        busy: null,
        busyMessage: null,
      }));
      broadcastCheckpointListChanged({
        checkpointRevision: res.checkpoint_revision,
        activeCheckpointId: get().activeCheckpointId,
        projectId: get().projectId,
      });
      return true;
    } catch (err) {
      set({ busy: null, busyMessage: null, error: toErrorBanner(err, 'Could not rename checkpoint') });
      return false;
    }
  },

  togglePin: async (checkpointId, pinned) => {
    set({ busy: 'updating', busyMessage: pinned ? 'Pinning checkpoint…' : 'Unpinning checkpoint…', error: null });
    try {
      const res = await updateCheckpoint(checkpointId, {
        pinned,
        expectedProjectId: get().projectId,
      });
      if (!pinned) {
        // Unpinning an automatic checkpoint may evict oldest unpinned autos on the server.
        await get().refresh();
      }
      set(s => ({
        checkpoints: pinned
          ? s.checkpoints.map(c => (c.id === checkpointId ? res.checkpoint : c))
          : s.checkpoints,
        checkpointRevision: res.checkpoint_revision,
        busy: null,
        busyMessage: null,
      }));
      broadcastCheckpointListChanged({
        checkpointRevision: res.checkpoint_revision,
        activeCheckpointId: get().activeCheckpointId,
        projectId: get().projectId,
      });
      return true;
    } catch (err) {
      set({ busy: null, busyMessage: null, error: toErrorBanner(err, 'Could not update pin state') });
      return false;
    }
  },

  deleteById: async (checkpointId) => {
    set({ busy: 'deleting', busyMessage: 'Deleting checkpoint…', error: null });
    try {
      await deleteCheckpoint(checkpointId, get().projectId);
      await get().refresh();
      set(s => ({
        previousCheckpointId: s.previousCheckpointId === checkpointId ? null : s.previousCheckpointId,
        compareLeftId: s.compareLeftId === checkpointId ? null : s.compareLeftId,
        compareRightId: s.compareRightId === checkpointId ? null : s.compareRightId,
        comparison: (s.compareLeftId === checkpointId || s.compareRightId === checkpointId) ? null : s.comparison,
        busy: null,
        busyMessage: null,
      }));
      broadcastCheckpointListChanged({
        checkpointRevision: get().checkpointRevision,
        activeCheckpointId: get().activeCheckpointId,
        projectId: get().projectId,
      });
      return true;
    } catch (err) {
      set({ busy: null, busyMessage: null, error: toErrorBanner(err, 'Could not delete checkpoint') });
      return false;
    }
  },

  runCompare: async (leftArg, rightArg) => {
    const leftId = leftArg !== undefined ? leftArg : get().compareLeftId;
    const rightId = rightArg !== undefined ? rightArg : get().compareRightId;
    const reqProjectId = get().projectId;
    const seq = ++compareRequestSeq;
    if (!leftId || !rightId) {
      set({ comparison: null, comparisonProjectId: null, comparing: false });
      return;
    }
    set({ comparison: null, comparisonProjectId: null, comparing: true, error: null });
    try {
      const res = await compareCheckpoints(leftId, rightId, reqProjectId);
      if (
        seq !== compareRequestSeq
        || get().projectId !== reqProjectId
        || get().compareLeftId !== leftId
        || get().compareRightId !== rightId
      ) {
        return;
      }
      set({ comparison: res.comparison, comparisonProjectId: reqProjectId, comparing: false });
    } catch (err) {
      if (seq !== compareRequestSeq) return;
      set({
        comparison: null,
        comparisonProjectId: null,
        comparing: false,
        error: toErrorBanner(err, 'Could not compare checkpoints'),
      });
    }
  },

  updateLimits: async (patch) => {
    set({ busy: 'settings', busyMessage: 'Updating checkpoint limits…', error: null });
    try {
      const res = await updateCheckpointSettings({ ...patch, expectedProjectId: get().projectId });
      await get().refresh();
      const rev = typeof res.checkpoint_revision === 'number' ? res.checkpoint_revision : get().checkpointRevision;
      set({
        limits: res.limits,
        physicalBytes: res.physical_bytes,
        checkpointRevision: rev,
        busy: null,
        busyMessage: null,
      });
      broadcastCheckpointListChanged({
        checkpointRevision: rev,
        activeCheckpointId: get().activeCheckpointId,
        projectId: res.project_id ?? get().projectId,
      });
      return true;
    } catch (err) {
      set({ busy: null, busyMessage: null, error: toErrorBanner(err, 'Could not update settings') });
      return false;
    }
  },

  openProjectById: async (projectId) => {
    try {
      const res = await openCheckpointProject(projectId);
      refreshRequestSeq += 1;
      compareRequestSeq += 1;
      restoreFinalizationSeq += 1;
      // Metadata-only project switch: NEVER clear `verificationFailed` or `lastVerificationWarning`
      // because the live workspace has not been verified or replaced.
      set({
        projectId: res.project_id,
        checkpoints: res.checkpoints ?? [],
        activeCheckpointId: res.active_checkpoint_id ?? null,
        checkpointRevision: Number(res.checkpoint_revision ?? 0),
        physicalBytes: Number(res.physical_bytes ?? 0),
        limits: res.limits ?? { ...DEFAULT_CHECKPOINT_LIMITS },
        recovery: res.recovery ?? null,
        compareLeftId: null,
        compareRightId: null,
        comparison: null,
        comparisonProjectId: null,
        comparing: false,
        initialized: true,
        drawerOpen: true,
      });
      broadcastCheckpointListChanged({
        checkpointRevision: Number(res.checkpoint_revision ?? 0),
        activeCheckpointId: res.active_checkpoint_id ?? null,
        projectId: res.project_id,
      });
      return true;
    } catch (err) {
      set({ error: toErrorBanner(err, 'Could not open checkpoint project') });
      return false;
    }
  },

  restoreRecoveryByProject: async (projectId, options = {}) => {
    const originatingGen = options.expectedGeneration ?? getWorkspaceGeneration();
    const originatingProjectId = get().projectId;
    let boundInitiatingProjectId = originatingProjectId;
    let boundGeneration: number | null = originatingGen;
    let boundProtectionToken: string | null = null;

    // Enforce the same fail-closed automatic safety backup guard as restoreById / branchFrom (H9, R8-H08, R10-H05, R13-M01):
    const isDirtyOrUnverified = !canSkipCheckpointAutoBackup(get());
    const allowSkipBackup = Boolean(options.skipAutoBackup) && !isDirtyOrUnverified;
    const hasWorkToProtect = workspaceHasProtectableWork(useBrowserStore.getState()) || isDirtyOrUnverified;
    if (!allowSkipBackup && hasWorkToProtect) {
      set({ busy: 'restoring', busyMessage: 'Saving automatic safety checkpoint…', error: null });
      const guard = await get().saveAutomatic({
        name: 'Before recovering workspace',
        reason: 'before_recovery_restore',
        actionLabel: 'recover the saved workspace',
        waitForPending: true,
        requireConsentOnFailure: isDirtyOrUnverified,
      });
      if (!guard.proceed) {
        if (guard.protectionToken) void releaseProtectionToken(guard.protectionToken, guard.projectId ?? boundInitiatingProjectId);
        set({ busy: null, busyMessage: null });
        return { restored: false, verified: false };
      }
      if (guard.protectionToken) {
        boundProtectionToken = guard.protectionToken;
      }
      if (!boundInitiatingProjectId) {
        boundInitiatingProjectId = guard.projectId ?? get().projectId ?? null;
      }
      if (boundGeneration === null && typeof guard.workspaceGeneration === 'number') {
        boundGeneration = guard.workspaceGeneration;
      }
      const genAfter = getWorkspaceGeneration();
      const projAfter = get().projectId;
      if (
        (boundGeneration !== null && genAfter !== null && genAfter !== boundGeneration)
        || (boundInitiatingProjectId !== null && projAfter !== null && projAfter !== boundInitiatingProjectId)
      ) {
        if (boundProtectionToken) void releaseProtectionToken(boundProtectionToken, boundInitiatingProjectId);
        set({
          busy: null,
          busyMessage: null,
          error: {
            code: 'workspace_replaced',
            message: 'Workspace or project changed while preparing the safety backup; recovery cancelled.',
          },
        });
        return { restored: false, verified: false };
      }
    }

    const myBusyToken = ++busyOpSeq;
    activeBusyToken = myBusyToken;
    set({ busy: 'restoring', busyMessage: 'Recovering unsaved workspace…', error: null });
    const opSeq = ++restoreFinalizationSeq;
    try {
      const res = await restoreRecoverySnapshot({
        projectId,
        expectedProjectId: boundInitiatingProjectId,
        expectedGeneration: boundGeneration ?? undefined,
        expectedDigest: options.expectedDigest,
        expectedUpdatedAt: options.expectedUpdatedAt,
        protectionToken: boundProtectionToken ?? undefined,
        requireEmptyWorkspace: options.requireEmptyWorkspace,
        verifyDisplayedReads: true,
      });
      if (!res.success || res.stale) {
        if (boundProtectionToken) void releaseProtectionToken(boundProtectionToken, boundInitiatingProjectId);
        await get().refresh();
        if (opSeq === restoreFinalizationSeq) {
          set({
            error: {
              code: 'workspace_replaced',
              message: 'A newer workspace change superseded this recovery restore.',
            },
          });
        }
        return { restored: false, verified: false };
      }
      const editAfterHydration = editSerial;
      const expectedFinalProjectId = res.project_id || projectId || null;
      await get().refresh();
      // Revalidate generation, project identity, and op sequence after awaited refresh (R6-3, H05).
      const latestObsAfterRefresh = getObservedWorkspaceGeneration();
      const curProjAfterRefresh = get().projectId;
      if (
        opSeq !== restoreFinalizationSeq
        || (typeof latestObsAfterRefresh === 'number' && typeof res.workspace_generation === 'number' && res.workspace_generation < latestObsAfterRefresh)
        || (expectedFinalProjectId !== null && curProjAfterRefresh !== null && curProjAfterRefresh !== expectedFinalProjectId)
      ) {
        return { restored: false, verified: false };
      }
      const verified = res.verification?.verified !== false;
      const editedDuringRefresh = editSerial !== editAfterHydration;
      const recMeta = res.payload?.checkpoint as { updated_at?: string; content_digest?: string | null } | undefined;
      const restoreSrc = (res.payload as { restore_source?: { content_digest?: string | null; updated_at?: string | null } } | undefined)?.restore_source;
      set(s => ({
        projectId: res.project_id || s.projectId,
        dirtySinceCheckpoint: editedDuringRefresh ? true : false,
        changeCountSinceCheckpoint: editedDuringRefresh ? Math.max(1, s.changeCountSinceCheckpoint) : 0,
        verificationFailed: !verified,
        lastVerificationWarning: !verified && res.verification
          ? {
              checkpointName: 'Recovered workspace',
              isRecovery: true,
              projectId: res.project_id || projectId || null,
              workspaceGeneration: res.workspace_generation,
              expectedDigest: options.expectedDigest ?? restoreSrc?.content_digest ?? recMeta?.content_digest ?? null,
              expectedUpdatedAt: options.expectedUpdatedAt ?? restoreSrc?.updated_at ?? recMeta?.updated_at ?? null,
              message: summarizeVerificationFailure(res.verification, 'Recovered workspace'),
              verification: res.verification,
            }
          : null,
        error: null,
      }));
      broadcastWorkspaceReplaced({
        workspaceGeneration: res.workspace_generation,
        checkpointRevision: get().checkpointRevision,
        activeCheckpointId: get().activeCheckpointId,
        checkpointName: 'Recovered session',
      });
      return { restored: true, verified };
    } catch (err) {
      // R15-M09: Best-effort project-bound release of safety reservation on browser transport failure.
      if (boundProtectionToken) void releaseProtectionToken(boundProtectionToken, boundInitiatingProjectId);
      if (opSeq === restoreFinalizationSeq) {
        set({ error: toErrorBanner(err, 'Could not recover workspace') });
      }
      return { restored: false, verified: false };
    } finally {
      if (activeBusyToken === myBusyToken) {
        set({ busy: null, busyMessage: null });
      }
    }
  },
}));
