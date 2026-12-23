/**
 * Workspace checkpoint bridge hook (mounted once in Browser.tsx).
 *
 * Handles:
 *  1. Acknowledged browser capture requested by Python (`client.checkpoint()`): settles
 *     pending refills & read settings, collects fresh detached state + displayed read scopes,
 *     and posts `/api/checkpoints/browser/capture_ack`.
 *  2. External workspace replacement (Python `client.restore_checkpoint()` or another window
 *     on the same workspace): fetches `/api/workspace/hydration`, hydrates the browser through
 *     `hydrateCheckpointPayload()`, verifies displayed reads, and posts `restore_ack`.
 *  3. Same-workspace multi-window BroadcastChannel sync (`windowSync.ts`) for instant
 *     checkpoint list & workspace replacement updates across tabs.
 *  4. Dirty-change tracking relative to the active checkpoint & periodic durable server-side
 *     crash-recovery persistence (`POST /api/checkpoints/recovery`).
 */
import { useEffect, useRef } from 'react';
import { isPublicMode } from '../utils/publicMode';
import { isSandboxPage } from '../utils/sandbox';
import { sessionRestoresInFlight, waitForSessionRestoresIdle } from '../utils/sessionRestore';
import { launchOfferPending, useLaunchUiStore } from '../utils/launchSession';
import { useBrowserStore } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import {
  PEER_LOCAL_BACKUP_STORAGE_KEY,
  loadPreservedLocalWorkFromStorage,
  useCheckpointStore,
} from '../stores/checkpointStore';
import { extensionKeys } from '../stores/storeExtensions';
import { useGalleryStore } from '../features/plots/gallery';
import { useWorkspaceStore } from '../features/plots/workspace';
import { useMetaLocusStore } from '../features/metaLocus/metaLocusStore';
import { AUTO_SAVE_VIEWPORT_KEYS, AUTO_SAVE_WATCHED_KEYS } from './useAutoSave';
import {
  acknowledgeBrowserCapture,
  acknowledgeBrowserRestore,
  getWorkspaceHydration,
  saveRecoverySnapshot,
} from '../api/checkpoints';
import { collectFrontendState } from '../api/session';
import { collectCheckpointState } from '../features/checkpoints/capture';
import { acknowledgeHydrationOnce, runCoordinatedHydration } from '../features/checkpoints/restore';
import { onCheckpointSyncMessage } from '../features/checkpoints/windowSync';
import { workspaceHasProtectableWork } from '../features/checkpoints/summary';
import { refillPendingKeys } from '../features/clusterRefill/awaitRefill';
import type { HiddenReads } from '../utils/panelDisplayScope';
import {
  clientWindowId,
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  isRestoringCheckpoint,
  observeWorkspaceGeneration,
  onPendingCheckpointOp,
  onWorkspaceGenerationAdvance,
  type PendingCheckpointOp,
} from '../features/checkpoints/workspaceGeneration';

const RECOVERY_INTERVAL_MS = 60_000;
const RECOVERY_DEBOUNCE_MS = 15_000;
const RECOVERY_RETRY_BACKOFF_MS = [5_000, 15_000, 30_000] as const;

export function useCheckpointBridge(): void {
  const completedOps = useRef(new Set<string>());
  const inFlightCaptureOps = useRef(new Set<string>());
  const hydratingRef = useRef(false);
  const drainScheduledRef = useRef(false);
  const queuedHydrate = useRef<{ targetGen: number; opId?: string } | null>(null);
  const dirtyVersionRef = useRef(0);
  const persistedVersionRef = useRef(0);
  const recoveryRetryCountRef = useRef(0);
  const recoveryInFlightRef = useRef(false);
  // Monotonic attachment epoch incremented on every project switch so delayed in-flight recovery
  // responses from project A can never overwrite project B's recovery metadata or pending edits (R4-3).
  const projectAttachmentEpochRef = useRef(0);
  // Capture the originating project & recovery CAS token when a dirty edit begins (R4-3)
  // so subsequent metadata refreshes never silently rewrite its precondition, and project
  // switches immediately invalidate any pending write from the previous project.
  const pendingBaseRef = useRef<{
    projectId: string | null;
    epoch: number;
    appliedGeneration: number | null;
    expectedDigest: string | null;
    expectedUpdatedAt: string | null;
    expectedAbsent: boolean;
  } | null>(null);

  useEffect(() => {
    const isRenderMode =
      (typeof window !== 'undefined' && Boolean((window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE))
      || isPublicMode()
      || isSandboxPage();
    if (isRenderMode) return;

    // Initial lazy load of checkpoint metadata so toolbar count badge is current immediately.
    void useCheckpointStore.getState().refresh();
    // Surface any preserved peer-replaced local backup surviving a tab reload (R10-H04).
    const restoredPeerBackup = loadPreservedLocalWorkFromStorage();
    if (restoredPeerBackup && !useCheckpointStore.getState().externalReplaceNotice) {
      useCheckpointStore.getState().noteExternalReplacement({
        checkpointName: 'a peer window replacement',
        previousCheckpointId: restoredPeerBackup.previousCheckpointId ?? null,
        hadUnsavedLocalEdits: true,
        preservedLocalSnapshot: restoredPeerBackup,
      });
    }

    const markCompleted = (opId?: string) => {
      if (!opId) return;
      completedOps.current.add(opId);
      if (completedOps.current.size > 64) {
        const first = completedOps.current.values().next().value;
        if (first) completedOps.current.delete(first);
      }
    };

    const scheduleDrain = () => {
      if (hydratingRef.current || drainScheduledRef.current) return;
      drainScheduledRef.current = true;
      // Coalesce synchronous generation-advance + pending-op events from the same heartbeat
      // into a single queued hydration pass and a single acknowledgment.
      queueMicrotask(() => {
        drainScheduledRef.current = false;
        void drainHydrateQueue();
      });
    };

    const enqueueHydrate = (targetGen: number, opId?: string) => {
      if (opId && completedOps.current.has(opId)) return;
      const applied = getWorkspaceGeneration() ?? 0;
      if (targetGen <= applied && !opId) return;
      const prev = queuedHydrate.current;
      if (!prev || targetGen > prev.targetGen || (targetGen === prev.targetGen && opId && !prev.opId)) {
        queuedHydrate.current = { targetGen, opId };
      }
      scheduleDrain();
    };

    const drainHydrateQueue = async () => {
      if (hydratingRef.current) return;
      hydratingRef.current = true;
      try {
        while (queuedHydrate.current) {
          const job = queuedHydrate.current;
          queuedHydrate.current = null;
          if (job.opId && completedOps.current.has(job.opId)) continue;
          const appliedBefore = getWorkspaceGeneration() ?? 0;
          if (job.targetGen <= appliedBefore && !job.opId) continue;

          try {
            const outcome = await runCoordinatedHydration(
              job.targetGen,
              () => getWorkspaceHydration(),
              { verifyDisplayedReads: true, settleTimeoutMs: 45_000 },
            );
            const payloadGen = typeof outcome.generation === 'number' ? outcome.generation : job.targetGen;
            const latestObsAfter = getObservedWorkspaceGeneration();
            if (
              outcome.skippedStale
              || (typeof latestObsAfter === 'number' && payloadGen < latestObsAfter)
            ) {
              const latestObserved = latestObsAfter ?? payloadGen;
              const pendingAfterFetch = queuedHydrate.current as { targetGen: number; opId?: string } | null;
              enqueueHydrate(latestObserved, pendingAfterFetch?.opId);
              continue;
            }
            // Reconcile any preserved peer local snapshot with the server's authoritative
            // preceding workspace safety backup identity (R11-H09)!
            const prevWs = (outcome.payload as {
              previous_workspace?: {
                project_id?: string | null;
                workspace_generation?: number | null;
                safety_checkpoint_id?: string | null;
              };
            } | undefined)?.previous_workspace;
            if (prevWs && typeof prevWs === 'object') {
              useCheckpointStore.getState().reconcilePreservedSnapshotBackend({
                previousGeneration: typeof prevWs.workspace_generation === 'number' ? prevWs.workspace_generation : null,
                previousProjectId: typeof prevWs.project_id === 'string' ? prevWs.project_id : null,
                safetyCheckpointId: typeof prevWs.safety_checkpoint_id === 'string' ? prevWs.safety_checkpoint_id : null,
                checkpointName: (outcome.payload?.checkpoint as { name?: string } | undefined)?.name ?? null,
              });
            }
            // Only run restoration bookkeeping & refresh when this caller OWNS a fresh hydration pass
            // (never on cached ACK retries [R6-4] or when joining an in-flight direct restore [M08]!).
            if (!outcome.reusedCached && !outcome.joinedInFlight) {
              const cp = outcome.payload?.checkpoint as {
                id?: string | null;
                name?: string;
                kind?: string;
                project_id?: string | null;
                content_digest?: string | null;
                updated_at?: string | null;
              } | undefined;
              const restoreSrc = outcome.payload?.restore_source as {
                kind?: string;
                project_id?: string | null;
                content_digest?: string | null;
                updated_at?: string | null;
              } | undefined;
              const hasRecoveryReceipt = Boolean(
                (restoreSrc?.kind === 'recovery' && restoreSrc.content_digest)
                || (cp?.kind === 'recovery' && cp.content_digest),
              );
              const isRecoveryPayload = Boolean(
                restoreSrc?.kind === 'recovery'
                || cp?.kind === 'recovery'
                || outcome.payload?.recovered === true
                || (!cp?.id && (cp?.name === 'Recovered session' || cp?.name === 'Recovered workspace' || cp?.name === 'Recovery snapshot')),
              );
              const activeId = (outcome.payload?.active_checkpoint_id as string | null | undefined) ?? cp?.id ?? null;
              // Never fabricate a digest-less recovery retry targeting a newly attached project B (R8-M09):
              // recovery retry identity MUST come strictly from restore_source or the recovery record itself.
              const recoveryProjectId = restoreSrc?.kind === 'recovery'
                ? (restoreSrc.project_id ?? null)
                : (cp?.kind === 'recovery' ? (cp.project_id ?? null) : null);
              const recoveryDigest = restoreSrc?.kind === 'recovery'
                ? (restoreSrc.content_digest ?? null)
                : (cp?.kind === 'recovery' ? (cp.content_digest ?? null) : null);
              const recoveryUpdatedAt = restoreSrc?.kind === 'recovery'
                ? (restoreSrc.updated_at ?? null)
                : (cp?.kind === 'recovery' ? (cp.updated_at ?? null) : null);
              useCheckpointStore.getState().noteRestored(activeId, {
                verification: outcome.verification,
                checkpointName: isRecoveryPayload ? 'Recovered workspace' : (cp?.name ?? null),
                projectId: isRecoveryPayload
                  ? recoveryProjectId
                  : (restoreSrc?.project_id ?? (outcome.payload?.project_id as string | undefined) ?? cp?.project_id ?? null),
                workspaceGeneration: payloadGen,
                isRecovery: isRecoveryPayload && hasRecoveryReceipt,
                expectedDigest: isRecoveryPayload ? recoveryDigest : null,
                expectedUpdatedAt: isRecoveryPayload ? recoveryUpdatedAt : null,
              });
              void useCheckpointStore.getState().refresh();
            }

            const effectiveOpId = job.opId ?? outcome.payload?.op_id;
            const obsBeforeAck = getObservedWorkspaceGeneration();
            if (typeof obsBeforeAck === 'number' && payloadGen < obsBeforeAck) {
              enqueueHydrate(obsBeforeAck);
              continue;
            }
            const acked = await acknowledgeHydrationOnce(
              () => acknowledgeBrowserRestore({
                ...(effectiveOpId ? { op_id: effectiveOpId } : {}),
                workspace_generation: payloadGen,
                verification: outcome.verification,
              }),
              { opId: effectiveOpId, workspaceGeneration: payloadGen },
            );
            if (acked && effectiveOpId) markCompleted(effectiveOpId);
          } catch (err) {
            const errCode = (err as { code?: string; status?: number } | null)?.code;
            const errStatus = (err as { status?: number } | null)?.status;
            // Retryable 409 publication_in_progress: NEVER cache or error-ACK a half-published generation;
            // retry shortly so we hydrate only the complete committed tuple (R11-H02)!
            if (errCode === 'publication_in_progress' || (errStatus === 409 && errCode !== 'workspace_replaced')) {
              setTimeout(() => {
                enqueueHydrate(job.targetGen, job.opId);
              }, 120);
              continue;
            }
            const message = err instanceof Error ? err.message : String(err);
            console.error('Checkpoint hydration failed:', err);
            await acknowledgeBrowserRestore({
              ...(job.opId ? { op_id: job.opId } : {}),
              workspace_generation: job.targetGen,
              error: message,
            }).catch(() => undefined);
          }
        }
      } finally {
        hydratingRef.current = false;
        if (queuedHydrate.current) scheduleDrain();
      }
    };

    const handleOp = async (op: PendingCheckpointOp) => {
      if (completedOps.current.has(op.op_id)) return;
      if (op.target_window_id && op.target_window_id !== clientWindowId()) return;

      if (op.type === 'capture') {
        if (inFlightCaptureOps.current.has(op.op_id)) return;
        inFlightCaptureOps.current.add(op.op_id);
        try {
          // Fail closed immediately BEFORE awaiting refills/settings if browser has not adopted
          // a valid workspace generation matching the issued capture op (H11).
          const preCaptureGen = getWorkspaceGeneration();
          if (
            typeof preCaptureGen !== 'number'
            || !Number.isFinite(preCaptureGen)
            || (typeof op.workspace_generation === 'number' && preCaptureGen !== op.workspace_generation)
          ) {
            throw new Error(
              `Browser workspace generation (${preCaptureGen ?? 'uninitialized'}) does not match capture op generation (${op.workspace_generation ?? 'unknown'}).`,
            );
          }
          const captured = await collectCheckpointState({ waitForPending: true, timeoutMs: 60_000 });
          const effectiveCaptureGen = captured.workspace_generation;
          if (
            typeof effectiveCaptureGen !== 'number'
            || !Number.isFinite(effectiveCaptureGen)
            || (typeof op.workspace_generation === 'number' && effectiveCaptureGen !== op.workspace_generation)
          ) {
            throw new Error(
              `Browser workspace generation (${effectiveCaptureGen ?? 'uninitialized'}) does not match capture op generation (${op.workspace_generation ?? 'unknown'}).`,
            );
          }
          const ackRes = await acknowledgeBrowserCapture({
            op_id: op.op_id,
            workspace_generation: effectiveCaptureGen,
            viewport: captured.viewport,
            frontend_state: captured.frontend_state,
            panel_read_scopes: captured.panel_read_scopes,
            reference_claim: captured.reference_claim,
            window_id: clientWindowId(),
          });
          if (ackRes.accepted || ackRes.stale) {
            markCompleted(op.op_id);
          }
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err);
          const errAck = await acknowledgeBrowserCapture({
            op_id: op.op_id,
            window_id: clientWindowId(),
            error: { code: 'browser_capture_failed', message },
          }).catch(() => ({ accepted: false, stale: false }));
          if (errAck.accepted || errAck.stale) {
            markCompleted(op.op_id);
          }
        } finally {
          inFlightCaptureOps.current.delete(op.op_id);
        }
        return;
      }

      if (op.type === 'hydrate' && typeof op.workspace_generation === 'number') {
        enqueueHydrate(op.workspace_generation, op.op_id);
      }
    };

    // Preserve local unsaved edits AT MOST ONCE per generation transition so broadcast-first
    // and polling-first orderings NEVER double-preserve or pair edits with a stale backend (R11-H09).
    let preservedForTransitionGen: number | null = null;

    const preservePeerUnsavedLocalWork = (
      nextGen: number,
      authoritativeSafetyCheckpointId?: string | null,
      authoritativePrevGen?: number | null,
      authoritativePrevProjectId?: string | null,
    ) => {
      if (preservedForTransitionGen === nextGen) return null;
      const ckpt = useCheckpointStore.getState();
      const hasUnsaved = dirtyVersionRef.current > persistedVersionRef.current
        || (ckpt.dirtySinceCheckpoint && ckpt.changeCountSinceCheckpoint > 0);
      if (!hasUnsaved || isRestoringCheckpoint() || sessionRestoresInFlight() > 0) return null;
      preservedForTransitionGen = nextGen;
      try {
        // Always record THIS tab's actual locally applied generation and project (NEVER adopt a
        // broadcast's predecessor generation over a missed generation, R12-H07)!
        const localAppliedGen = getWorkspaceGeneration();
        const localProjectId = ckpt.projectId ?? null;
        // Require EXPLICIT non-null positive-integer equality of BOTH generation AND project identity before
        // certifying backend correspondence (missing/null generation or project identity is NEVER valid, R13-M02, R15-M08)!
        const validLocalGen = typeof localAppliedGen === 'number' && Number.isInteger(localAppliedGen) && localAppliedGen >= 1;
        const validAuthoritativeGen = typeof authoritativePrevGen === 'number' && Number.isInteger(authoritativePrevGen) && authoritativePrevGen >= 1;
        const genMatches = validLocalGen && validAuthoritativeGen && authoritativePrevGen === localAppliedGen;
        const projMatches =
          Boolean(localProjectId)
          && Boolean(authoritativePrevProjectId)
          && authoritativePrevProjectId === localProjectId;
        // Mark backend verified ONLY when authoritative predecessor metadata matches THIS tab's
        // exact positive locally applied generation AND project; otherwise preserve as unverified!
        const linkedBackendId = (authoritativeSafetyCheckpointId && genMatches && projMatches)
          ? authoritativeSafetyCheckpointId
          : null;
        const linkedProjectId = localProjectId;
        let storageWarning: string | null = null;
        const snapshot = {
          generation: validLocalGen ? localAppliedGen : null,
          savedAt: new Date().toISOString(),
          frontendState: collectFrontendState(),
          projectId: linkedProjectId,
          previousCheckpointId: linkedBackendId,
          previousBackendVerified: Boolean(linkedBackendId) && validLocalGen,
          storageWarning: null as string | null,
        };
        try {
          sessionStorage.setItem(PEER_LOCAL_BACKUP_STORAGE_KEY, JSON.stringify(snapshot));
        } catch (err) {
          storageWarning = err instanceof Error
            ? `Could not persist local backup to sessionStorage (${err.message}); keeping in-memory copy until tab reload.`
            : 'Could not persist local backup to sessionStorage; keeping in-memory copy until tab reload.';
          snapshot.storageWarning = storageWarning;
        }
        return snapshot;
      } catch {
        return null;
      }
    };

    const unsubOp = onPendingCheckpointOp(op => {
      void handleOp(op);
    });
    const unsubGen = onWorkspaceGenerationAdvance(nextGen => {
      // If this tab is currently running its own session import, wait for it to finish
      // before deciding whether an external generation advance still needs hydration;
      // otherwise a status/heartbeat poll during POST /api/session/import races with a
      // checkpoint-mode displayed-read verification over the session import.
      if (sessionRestoresInFlight() > 0) {
        void waitForSessionRestoresIdle().then(() => {
          const applied = getWorkspaceGeneration() ?? 0;
          const latest = Math.max(nextGen, getObservedWorkspaceGeneration() ?? 0);
          if (latest > applied) {
            enqueueHydrate(latest);
          }
        });
        return;
      }
      // Preserve unsaved local frontend edits at most once per transition; if broadcast already
      // ran first for nextGen, preservePeerUnsavedLocalWork returns null (R11-H09).
      const preserved = preservePeerUnsavedLocalWork(nextGen);
      if (preserved) {
        useCheckpointStore.getState().noteExternalReplacement({
          previousCheckpointId: preserved.previousCheckpointId,
          hadUnsavedLocalEdits: true,
          preservedLocalSnapshot: preserved,
        });
      }
      // Same-project workspace replacements also advance attachment epoch so delayed gen-1
      // recovery responses can NEVER overwrite gen-2 recovery metadata or CAS preconditions (M07).
      projectAttachmentEpochRef.current += 1;
      pendingBaseRef.current = null;
      persistedVersionRef.current = dirtyVersionRef.current;
      recoveryRetryCountRef.current = 0;
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      enqueueHydrate(nextGen);
    });

    // Multi-window same-workspace BroadcastChannel sync (instant peer notification).
    const unsubSync = onCheckpointSyncMessage(msg => {
      if (msg.type === 'list-changed') {
        void useCheckpointStore.getState().refresh();
      } else if (msg.type === 'workspace-replaced') {
        const currentObs = getObservedWorkspaceGeneration() ?? getWorkspaceGeneration() ?? 0;
        // If revision polling ALREADY observed this exact transition BEFORE BroadcastChannel arrived,
        // reconcile the already-preserved local snapshot with the broadcast's authoritative safety backup ID
        // rather than silently discarding it (R11-H09)!
        if (typeof msg.workspaceGeneration === 'number' && msg.workspaceGeneration <= currentObs) {
          if (msg.workspaceGeneration === currentObs && msg.previousCheckpointId) {
            const validPrevGen =
              typeof msg.previousGeneration === 'number'
              && Number.isInteger(msg.previousGeneration)
              && msg.previousGeneration >= 1;
            useCheckpointStore.getState().reconcilePreservedSnapshotBackend({
              // R14-M01 / R15-M08: Preserve absent/invalid predecessor generation as unknown (NEVER infer by subtracting 1!).
              previousGeneration: validPrevGen ? msg.previousGeneration : null,
              previousProjectId: msg.previousProjectId ?? null,
              safetyCheckpointId: msg.previousCheckpointId,
              checkpointName: msg.checkpointName ?? null,
            });
          }
          return;
        }
        const preserved = preservePeerUnsavedLocalWork(
          msg.workspaceGeneration,
          msg.previousCheckpointId,
          msg.previousGeneration,
          msg.previousProjectId,
        );
        useCheckpointStore.getState().noteExternalReplacement({
          checkpointName: msg.checkpointName,
          previousCheckpointId: msg.previousCheckpointId ?? null,
          hadUnsavedLocalEdits: Boolean(preserved),
          preservedLocalSnapshot: preserved,
        });
        observeWorkspaceGeneration(msg.workspaceGeneration);
        void useCheckpointStore.getState().refresh();
      }
    });

    let debounceTimer: ReturnType<typeof setTimeout> | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;

    const scheduleRecoveryRetry = () => {
      if (retryTimer) return;
      const idx = Math.min(recoveryRetryCountRef.current, RECOVERY_RETRY_BACKOFF_MS.length - 1);
      const delay = RECOVERY_RETRY_BACKOFF_MS[idx];
      recoveryRetryCountRef.current += 1;
      retryTimer = setTimeout(() => {
        retryTimer = null;
        void flushRecovery();
      }, delay);
    };

    const hasDurableRecoveryWork = () => {
      const st = useBrowserStore.getState();
      if (workspaceHasProtectableWork(st)) return true;
      const ra = useReadActionsStore.getState();
      if (Object.values(ra.excludedReadIds ?? {}).some(s => s && s.size > 0)) return true;
      if ((ra.pinnedReadIds?.length ?? 0) > 0) return true;
      const galleryEntries = useGalleryStore.getState().entries ?? [];
      if (galleryEntries.some(e => e && e.status !== 'working')) return true;
      return false;
    };

    // Dirty tracking + periodic durable server-side crash-recovery save (idle-gated so it never
    // competes with active read loads, clustering, refill, undecided launch offers, unknown server
    // recovery status, or failed verification warnings that still protect an earlier snapshot).
    const flushRecovery = async () => {
      if (dirtyVersionRef.current <= persistedVersionRef.current || recoveryInFlightRef.current) return;
      if (isRestoringCheckpoint() || sessionRestoresInFlight() > 0) return;
      if (useLaunchUiStore.getState().restoring || useLaunchUiStore.getState().deciding || launchOfferPending()) return;
      const ckpt = useCheckpointStore.getState();
      if (
        !ckpt.initialized
        || ckpt.busy !== null
        || ckpt.launchDecisionPending
        || ckpt.serverRecoveryOfferActive
        || ckpt.serverRecoveryStatusUnknown
        || ckpt.verificationFailed
      ) {
        return;
      }
      if (!hasDurableRecoveryWork()) return;
      const st = useBrowserStore.getState();
      const panelKeys = st.panels
        .filter(p => p.contentType === 'dataset' && p.datasetId)
        .map(p => p.stateKey ?? p.datasetId!);
      const hidden = useReadActionsStore.getState().excludedReadIds as HiddenReads;
      if (refillPendingKeys(st, panelKeys, hidden).length > 0) return;
      const tracks = Object.values(st.readTrackStatus ?? {});
      if (tracks.some(t => t && (t.loading || t.stale))) return;

      const targetVersion = dirtyVersionRef.current;
      const boundBase = pendingBaseRef.current;
      if (!boundBase) {
        // Never mark unresolved conflicted edits as persisted when pendingBaseRef is cleared (R8-M07).
        return;
      }
      // Project/epoch/generation changed since this edit started: drop stale pending write (R4-3B, M07).
      const liveGenAtStart = getWorkspaceGeneration();
      if (
        boundBase.epoch !== projectAttachmentEpochRef.current
        || (boundBase.appliedGeneration !== null && liveGenAtStart !== null && boundBase.appliedGeneration !== liveGenAtStart)
        || (boundBase.projectId !== null && ckpt.projectId !== boundBase.projectId)
      ) {
        pendingBaseRef.current = null;
        persistedVersionRef.current = Math.max(persistedVersionRef.current, targetVersion);
        recoveryRetryCountRef.current = 0;
        return;
      }

      const reqEpoch = projectAttachmentEpochRef.current;
      const reqProjectId = boundBase.projectId ?? ckpt.projectId;
      const reqGen = boundBase.appliedGeneration ?? liveGenAtStart;
      recoveryInFlightRef.current = true;
      try {
        // Always send the ORIGINAL CAS recovery token captured when the edit started (R4-3A),
        // never silently adopting a peer's newer token from an intervening metadata refresh.
        const casOptions = boundBase.expectedAbsent
          ? { expectedAbsent: true }
          : {
              expectedDigest: boundBase.expectedDigest,
              expectedUpdatedAt: boundBase.expectedUpdatedAt,
            };
        const res = await saveRecoverySnapshot({
          autoThumbnail: false,
          expectedProjectId: reqProjectId,
          ...casOptions,
        });
        // Isolate async completion across BOTH project switches AND same-project generation replacements (R4-3, M07)!
        const liveGenAfter = getWorkspaceGeneration();
        if (
          projectAttachmentEpochRef.current !== reqEpoch
          || (reqGen !== null && liveGenAfter !== null && liveGenAfter !== reqGen)
          || (reqProjectId !== null && useCheckpointStore.getState().projectId !== reqProjectId)
        ) {
          return;
        }
        if (res?.skipped) {
          scheduleRecoveryRetry();
        } else {
          if (res?.recovery) {
            useCheckpointStore.getState().setRecovery(res.recovery);
          }
          persistedVersionRef.current = Math.max(persistedVersionRef.current, targetVersion);
          recoveryRetryCountRef.current = 0;
          if (dirtyVersionRef.current <= targetVersion) {
            pendingBaseRef.current = null;
          } else if (res?.recovery) {
            pendingBaseRef.current = {
              projectId: res.project_id ?? boundBase.projectId ?? useCheckpointStore.getState().projectId,
              epoch: reqEpoch,
              appliedGeneration: reqGen,
              expectedDigest: res.recovery.content_digest ?? null,
              expectedUpdatedAt: res.recovery.updated_at ?? null,
              expectedAbsent: false,
            };
          }
        }
      } catch (err) {
        const liveGenAfterErr = getWorkspaceGeneration();
        if (
          projectAttachmentEpochRef.current !== reqEpoch
          || (reqGen !== null && liveGenAfterErr !== null && liveGenAfterErr !== reqGen)
          || (reqProjectId !== null && useCheckpointStore.getState().projectId !== reqProjectId)
        ) {
          return;
        }
        const code = (err as { code?: string; status?: number } | null)?.code;
        if (code === 'recovery_changed' || code === 'project_switched') {
          // Another workspace on this project published a newer durable recovery snapshot or switched projects:
          // stop blindly overwriting the peer's newer recovery. For recovery_changed, NEVER advance
          // persistedVersionRef so edits made during the conflicted write stay explicitly unresolved/dirty (R8-M07)!
          pendingBaseRef.current = null;
          recoveryRetryCountRef.current = 0;
          if (code === 'project_switched') {
            persistedVersionRef.current = Math.max(persistedVersionRef.current, targetVersion);
          } else {
            useCheckpointStore.setState({
              dirtySinceCheckpoint: true,
              error: {
                code: 'recovery_changed',
                message: 'A newer crash-recovery snapshot was saved from another window on this project; this window\'s background recovery write was skipped to avoid overwriting it.',
              },
            });
          }
          void useCheckpointStore.getState().refresh();
        } else {
          // Transient network/disk failure: keep dirtyVersionRef > persistedVersionRef and retry with backoff.
          scheduleRecoveryRetry();
        }
      } finally {
        recoveryInFlightRef.current = false;
        // If edits for a newly attached project or generation arrived while a stale request was in flight, ensure they flush.
        if (
          dirtyVersionRef.current > persistedVersionRef.current
          && pendingBaseRef.current !== null
          && !debounceTimer
          && !retryTimer
        ) {
          debounceTimer = setTimeout(() => {
            debounceTimer = null;
            void flushRecovery();
          }, RECOVERY_DEBOUNCE_MS);
        }
      }
    };

    const markRecoveryDirty = (markCheckpointDirty: boolean) => {
      if (isRestoringCheckpoint() || sessionRestoresInFlight() > 0) return;
      if (useLaunchUiStore.getState().restoring) return;
      if (markCheckpointDirty) {
        useCheckpointStore.getState().noteLocalChange();
      }
      const curGen = getWorkspaceGeneration();
      if (
        pendingBaseRef.current === null
        || pendingBaseRef.current.epoch !== projectAttachmentEpochRef.current
        || (pendingBaseRef.current.appliedGeneration !== null && curGen !== null && pendingBaseRef.current.appliedGeneration !== curGen)
      ) {
        const ckpt = useCheckpointStore.getState();
        pendingBaseRef.current = {
          projectId: ckpt.projectId,
          epoch: projectAttachmentEpochRef.current,
          appliedGeneration: curGen,
          expectedDigest: ckpt.recovery?.content_digest ?? null,
          expectedUpdatedAt: ckpt.recovery?.updated_at ?? null,
          expectedAbsent: !ckpt.recovery,
        };
      }
      dirtyVersionRef.current += 1;
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        void flushRecovery();
      }, RECOVERY_DEBOUNCE_MS);
    };

    // Invalidate pending dirty writes and advance attachment epoch immediately on project switch (R4-3).
    const unsubCheckpoint = useCheckpointStore.subscribe((state, prev) => {
      if (prev.projectId !== null && state.projectId !== prev.projectId) {
        projectAttachmentEpochRef.current += 1;
        pendingBaseRef.current = null;
        persistedVersionRef.current = dirtyVersionRef.current;
        recoveryRetryCountRef.current = 0;
        if (debounceTimer) {
          clearTimeout(debounceTimer);
          debounceTimer = null;
        }
        if (retryTimer) {
          clearTimeout(retryTimer);
          retryTimer = null;
        }
      }
    });

    const unsubBrowser = useBrowserStore.subscribe((state, prev) => {
      if (isRestoringCheckpoint() || sessionRestoresInFlight() > 0) return;
      if (useLaunchUiStore.getState().restoring) return;
      const analysisChanged =
        state.datasets !== prev.datasets
        || state.currentGenome !== prev.currentGenome
        || state.fastaPath !== prev.fastaPath
        || AUTO_SAVE_WATCHED_KEYS.some(key => state[key] !== prev[key])
        || extensionKeys().some(
          key => (state as unknown as Record<string, unknown>)[key] !== (prev as unknown as Record<string, unknown>)[key],
        );
      const viewportChanged = AUTO_SAVE_VIEWPORT_KEYS.some(key => state[key] !== prev[key]);
      if (analysisChanged || viewportChanged) {
        markRecoveryDirty(analysisChanged || viewportChanged);
      }
    });

    const unsubReadActions = useReadActionsStore.subscribe((state, prev) => {
      if (
        state.excludedReadIds === prev.excludedReadIds
        && state.pinnedReadIds === prev.pinnedReadIds
      ) {
        return;
      }
      markRecoveryDirty(true);
    });

    const unsubGallery = useGalleryStore.subscribe((state, prev) => {
      if (state === prev) return;
      markRecoveryDirty(true);
    });

    const unsubMeta = useMetaLocusStore.subscribe((state, prev) => {
      if (state.spec === prev.spec && state.seed === prev.seed && state.count === prev.count && state.view === prev.view) return;
      markRecoveryDirty(true);
    });

    const unsubWorkspace = useWorkspaceStore.subscribe((state, prev) => {
      if (state.view === prev.view && state.plotsTab === prev.plotsTab) return;
      markRecoveryDirty(true);
    });

    const periodicTimer = setInterval(() => {
      if (dirtyVersionRef.current > persistedVersionRef.current) void flushRecovery();
    }, RECOVERY_INTERVAL_MS);

    return () => {
      unsubOp();
      unsubGen();
      unsubSync();
      unsubCheckpoint();
      unsubBrowser();
      unsubReadActions();
      unsubGallery();
      unsubMeta();
      unsubWorkspace();
      clearInterval(periodicTimer);
      if (debounceTimer) clearTimeout(debounceTimer);
      if (retryTimer) clearTimeout(retryTimer);
    };
  }, []);
}
