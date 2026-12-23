/**
 * Automated adversarial regression suite covering ALL frontend findings from Round 8 audit:
 * R8-H06: Peer window receiving generation advance preserves unsaved local frontend snapshot + prior generation.
 * R8-H08: Cold restoreById, branchFrom, and restoreRecoveryByProject propagate guard.workspaceGeneration into expectedGeneration.
 * R8-H09: Dirty workspace + unsupported_remote_source / incomplete_consensus_export opens autoFailurePrompt (never silently proceeds),
 *         auto_checkpoints_disabled skips silently, and saveAutomatic passes waitForPending=true.
 * R8-M04: Empty replacement ({viewport:{}, frontend:{}}) resets chrom, start, end, and selectedPeaks to baseline.
 * R8-M07: recovery_changed during outstanding write with newer dirty edit keeps dirtySinceCheckpoint=true (never marks edits persisted).
 * R8-M08: saveManual returning rev 4 when refresh observes authoritative rev 5 / active B preserves B and does not broadcast rev 4.
 * R8-M09: Recovery hydration after project switch without restore_source digest does not fabricate digest-less retry targeting project B.
 * R8-M15: decideServerRecoveryOffer offers dataset-free recovery snapshots carrying selected_features_count / hub_anchors_count / has_work.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useGalleryStore } from '../plots/gallery';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import {
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { closeCheckpointSyncChannelForTests } from './windowSync';
import { CheckpointDrawer } from './CheckpointDrawer';
import { guardDestructiveActionWithContext } from './autoCheckpoint';
import { decideServerRecoveryOffer } from '../../components/controls/CrashRecoveryBanner';
import { applyImportedState } from '../../api/session';
import * as checkpointsApi from '../../api/checkpoints';
import * as restoreMod from './restore';
import * as launchSession from '../../utils/launchSession';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import type { CheckpointRecord } from '../../api/checkpoints';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<CheckpointRecord> = {}): CheckpointRecord {
  return {
    id: 'cp-r8test01',
    project_id: 'proj-r8test01',
    name: 'Baseline',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: null,
    content_digest: 'd'.repeat(64),
    summary: { dataset_count: 1, panel_count: 1 },
    logical_bytes: 512,
    stored_bytes: 256,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 Round 8 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root | null = null;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    localStorage.clear();
    sessionStorage.clear();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    closeCheckpointSyncChannelForTests();
    launchSession.setLaunchOfferPending(false);
    launchSession.useLaunchUiStore.setState({ deciding: false, restoring: false, offerShown: false, lastSession: null });
    useBrowserStore.setState({
      publicMode: false,
      chrom: 'chr19',
      start: 1000,
      end: 5000,
      datasets: [{ id: 'ds1', label: 'DS1', path: '/tmp/ds1.bam', data_type: 'bam', color: '#3b82f6' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', height: 200 } as any],
      currentGenome: 'hg38',
      hasFasta: true,
      fastaPath: null,
      activeReadIds: { ds1: ['r1'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      selectedPeaks: new Set(),
      selectedFeatures: [],
      compositeTracks: [],
      _historyStack: [],
      _historyIndex: -1,
    } as any);
    useReadActionsStore.getState().reset();
    useGalleryStore.setState({ entries: [] } as any);
    useConfirmedQualityFilters.setState({
      key: shownQualityKey(useBrowserStore.getState()),
      revision: 1,
      pending: 0,
      failed: null,
    });
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: true,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r8test01',
      checkpoints: [],
      activeCheckpointId: null,
      previousCheckpointId: null,
      checkpointRevision: 1,
      physicalBytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      recovery: null,
      loading: false,
      initialized: true,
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
      comparing: false,
      autoFailurePrompt: null,
    });
  });

  afterEach(() => {
    if (root) {
      act(() => { root!.unmount(); });
      root = null;
    }
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  // -------------------------------------------------------------------------
  // R8-H06 — Peer window preserves unsaved local frontend edits + generation before replacement
  // -------------------------------------------------------------------------
  it('R8-H06: peer window generation advance preserves unsaved local frontend snapshot + prior generation', async () => {
    setWorkspaceGeneration(3);
    useBrowserStore.setState({
      chrom: 'chr7',
      start: 2222,
      end: 4444,
      selectedPeaks: new Set([99]),
    } as any);

    vi.spyOn(checkpointsApi, 'getWorkspaceHydration').mockResolvedValue({
      success: true,
      workspace_generation: 4,
      project_id: 'proj-r8test01',
      checkpoint_revision: 4,
      checkpoint: makeRecord({ id: 'cp-peer', name: 'Peer Restore' }),
      payload: {
        session: { version: '2.0', viewport: { chrom: 'chr19', start: 1000, end: 5000 }, datasets: [], frontend: {} },
        panel_read_scopes: {},
      },
      op_id: 'op-peer-4',
    } as any);
    vi.spyOn(checkpointsApi, 'acknowledgeBrowserRestore').mockResolvedValue({ success: true } as any);
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r8test01',
      active_checkpoint_id: 'cp-peer',
      workspace_generation: 4,
      checkpoint_revision: 4,
      physical_bytes: 512,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [makeRecord({ id: 'cp-peer', name: 'Peer Restore' })],
    });
    vi.spyOn(restoreMod, 'runCoordinatedHydration').mockResolvedValue({
      applied: true,
      verification: { verified: true, panels: [] },
    } as any);

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    root = createRoot(container);
    await act(async () => { root!.render(<BridgeHost />); });

    // Make unsaved local edit in peer window before generation advances to 4 (exercises real bridge dirty listener)
    act(() => {
      useReadActionsStore.setState({ pinnedReadIds: ['local-unsaved-read'] });
    });

    await act(async () => {
      observeWorkspaceGeneration(4);
      await new Promise(r => setTimeout(r, 30));
    });

    const notice = useCheckpointStore.getState().externalReplaceNotice;
    expect(notice).not.toBeNull();
    expect(notice?.hadLocalChanges).toBe(true);
    expect(notice?.preservedLocalSnapshot).not.toBeNull();
    expect(notice?.preservedLocalSnapshot?.generation).toBe(3);
    expect(notice?.preservedLocalSnapshot?.frontendState).toBeDefined();
    const persistedRaw = sessionStorage.getItem('fiberbrowser.peerReplacedLocalBackup');
    expect(persistedRaw).not.toBeNull();
    expect(JSON.parse(persistedRaw!).generation).toBe(3);
  });

  // -------------------------------------------------------------------------
  // R8-H08 — Cold restoreById, branchFrom, and restoreRecoveryByProject propagate guard.workspaceGeneration
  // -------------------------------------------------------------------------
  it('R8-H08: cold restoreById, branchFrom, and restoreRecoveryByProject pass guard.workspaceGeneration as expectedGeneration', async () => {
    const cpTarget = makeRecord({ id: 'cp-cold-target', project_id: 'proj-cold01', name: 'Cold Target' });
    useCheckpointStore.setState({
      checkpoints: [cpTarget],
      projectId: null,
      dirtySinceCheckpoint: true,
    });

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: true,
      checkpointId: 'cp-auto-cold',
      protectionToken: 'prot:coldtok01',
      projectId: 'proj-cold01',
      workspaceGeneration: 1,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-cold01',
      active_checkpoint_id: cpTarget.id,
      workspace_generation: 2,
      checkpoint_revision: 2,
      physical_bytes: 512,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [cpTarget],
    });

    // 1) Cold restoreById (applied generation is null!)
    const restoreSpy = vi.spyOn(checkpointsApi, 'restoreCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      checkpoint_revision: 2,
      checkpoint: cpTarget,
      verification: { verified: true, panels: [] },
    } as any);
    expect(await useCheckpointStore.getState().restoreById(cpTarget.id)).toBe(true);
    expect(restoreSpy).toHaveBeenCalledWith(
      cpTarget.id,
      expect.objectContaining({
        expectedGeneration: 1,
        protectionToken: 'prot:coldtok01',
      }),
    );

    // 2) Cold branchFrom (reset generation to null!)
    resetWorkspaceGenerationForTests();
    useCheckpointStore.setState({ projectId: null, dirtySinceCheckpoint: true });
    const branchSpy = vi.spyOn(checkpointsApi, 'branchCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      checkpoint_revision: 3,
      checkpoint: makeRecord({ id: 'cp-branch-cold', project_id: 'proj-cold01', name: 'Branch' }),
      verification: { verified: true, panels: [] },
    } as any);
    const branched = await useCheckpointStore.getState().branchFrom(cpTarget.id, { name: 'Branch' });
    expect(branched).not.toBeNull();
    expect(branchSpy).toHaveBeenCalledWith(
      cpTarget.id,
      expect.objectContaining({
        expectedGeneration: 1,
        protectionToken: 'prot:coldtok01',
      }),
    );

    // 3) Cold restoreRecoveryByProject (reset generation to null!)
    resetWorkspaceGenerationForTests();
    useCheckpointStore.setState({ projectId: null, dirtySinceCheckpoint: true });
    const recRestoreSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot').mockResolvedValue({
      success: true,
      project_id: 'proj-cold01',
      workspace_generation: 2,
      verification: { verified: true, panels: [] },
    } as any);
    const recOut = await useCheckpointStore.getState().restoreRecoveryByProject('proj-cold01', {
      expectedDigest: 'dig-1',
    });
    expect(recOut.restored).toBe(true);
    expect(recRestoreSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: 'proj-cold01',
        expectedGeneration: 1,
      }),
    );
    expect(saveAutoSpy).toHaveBeenCalledTimes(3);
  });

  // -------------------------------------------------------------------------
  // R8-H09 — Dirty workspace + unsupported_remote_source opens autoFailurePrompt; waitForPending=true
  // -------------------------------------------------------------------------
  it('R8-H09: unsupported_remote_source opens consent prompt, auto_checkpoints_disabled skips, and waitForPending=true', async () => {
    useCheckpointStore.setState({ dirtySinceCheckpoint: true, autoPromptHostMounted: true });
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint');

    // 1) unsupported_remote_source MUST pause for explicit consent (NEVER silently proceed!)
    createSpy.mockRejectedValueOnce(
      Object.assign(new Error('Remote BAM not yet supported.'), {
        code: 'unsupported_remote_source',
        category: 'unsupported',
      }),
    );
    const guardPromise = guardDestructiveActionWithContext({
      reason: 'before_session_replace',
      name: 'Before session replace',
      actionLabel: 'replace the current session',
    });
    await new Promise(r => setTimeout(r, 20));
    expect(createSpy).toHaveBeenCalledWith(
      'Before session replace',
      expect.objectContaining({ waitForPending: true }),
    );
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    expect(useCheckpointStore.getState().autoFailurePrompt?.code).toBe('unsupported_remote_source');
    useCheckpointStore.getState().resolveAutoFailurePrompt(false);
    const canceled = await guardPromise;
    expect(canceled.proceed).toBe(false);
    expect(canceled.backupCreated).toBe(false);

    // 2) Deliberate opt-out (auto_checkpoints_disabled) skips silently without prompting
    createSpy.mockRejectedValueOnce(
      Object.assign(new Error('Automatic checkpoints disabled.'), {
        code: 'auto_checkpoints_disabled',
        category: 'storage',
      }),
    );
    const skipped = await guardDestructiveActionWithContext({
      reason: 'before_session_replace',
      name: 'Before session replace',
      actionLabel: 'replace the current session',
    });
    expect(skipped.proceed).toBe(true);
    expect(useCheckpointStore.getState().autoFailurePrompt).toBeNull();
  });

  // -------------------------------------------------------------------------
  // R8-M04 — Empty replacement clears previous viewport (chrom/start/end) and selectedPeaks
  // -------------------------------------------------------------------------
  it('R8-M04: empty replacement resets chrom, start, end, and selectedPeaks to initial baseline', () => {
    const baseline = useBrowserStore.getInitialState();
    useBrowserStore.setState({
      chrom: 'chrR8',
      start: 1234,
      end: 9876,
      selectedPeaks: new Set([33]),
    } as any);

    applyImportedState({ viewport: {}, frontend: {} }, { checkpointMode: true });

    const st = useBrowserStore.getState();
    expect(st.chrom).toBe(baseline.chrom);
    expect(st.start).toBe(baseline.start);
    expect(st.end).toBe(baseline.end);
    expect(st.selectedPeaks.size).toBe(0);
  });

  // -------------------------------------------------------------------------
  // R8-M07 — recovery_changed during outstanding write keeps newer dirty edits unresolved
  // -------------------------------------------------------------------------
  it('R8-M07: recovery_changed conflict during in-flight write does not mark newer dirty edits persisted', async () => {
    setWorkspaceGeneration(1);
    let rejectFirst!: (err: unknown) => void;
    const saveRecSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot')
      .mockImplementationOnce(() => new Promise((_res, rej) => { rejectFirst = rej; }))
      .mockResolvedValue({
        success: true,
        skipped: false,
        recovery: {
          project_id: 'proj-r8test01',
          updated_at: new Date().toISOString(),
          content_digest: 'dig-after-retry',
          summary: { dataset_count: 1, panel_count: 1 },
        },
      } as any);

    useCheckpointStore.setState({
      recovery: {
        project_id: 'proj-r8test01',
        updated_at: '2026-12-22T00:00:00Z',
        content_digest: 'dig-base',
        summary: { dataset_count: 1, panel_count: 1 },
      },
    });

    vi.useFakeTimers();
    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    root = createRoot(container);
    await act(async () => { root!.render(<BridgeHost />); });

    // Edit 1 (watched analysis edit -> 15s debounce!) -> triggers recovery save
    act(() => {
      useReadActionsStore.setState({ pinnedReadIds: ['r1'] });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_200);
    });
    expect(saveRecSpy).toHaveBeenCalledTimes(1);

    // Edit 2 arrives while Write 1 is still in flight!
    act(() => {
      useReadActionsStore.setState({ pinnedReadIds: ['r1', 'r2'] });
    });

    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r8test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 2,
      physical_bytes: 512,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [],
    });

    // Write 1 fails with recovery_changed!
    await act(async () => {
      rejectFirst(Object.assign(new Error('Recovery changed'), { code: 'recovery_changed', status: 409 }));
      await Promise.resolve();
      await Promise.resolve();
    });

    // Advance periodic 60s timer too: MUST NOT silently mark conflicted edits persisted!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_500);
    });

    // Dirty state MUST STILL be true and conflict surfaced!
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().error?.code).toBe('recovery_changed');
  });

  // -------------------------------------------------------------------------
  // R8-M08 — saveManual returning rev 4 never overrides authoritative rev 5 / active B
  // -------------------------------------------------------------------------
  it('R8-M08: saveManual at rev 4 preserves authoritative rev 5 and active B from refresh without broadcasting rev 4', async () => {
    setWorkspaceGeneration(1);
    const cpA = makeRecord({ id: 'cp-A', name: 'A' });
    const cpB = makeRecord({ id: 'cp-B', name: 'B' });

    const bcReceived: unknown[] = [];
    const peer = new BroadcastChannel('fiberbrowser:ckpt:sync:main');
    peer.onmessage = ev => bcReceived.push(ev.data);

    vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: cpA,
      deduplicated: false,
      workspace_generation: 1,
      checkpoint_revision: 4,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r8test01',
      active_checkpoint_id: cpB.id,
      workspace_generation: 1,
      checkpoint_revision: 5,
      physical_bytes: 1024,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [cpB],
    });

    await useCheckpointStore.getState().saveManual('A');
    await new Promise(r => setTimeout(r, 20));
    peer.close();

    const st = useCheckpointStore.getState();
    expect(st.checkpointRevision).toBe(5);
    expect(st.activeCheckpointId).toBe(cpB.id);
    expect(st.checkpoints.map(c => c.id)).toEqual([cpB.id]);
    // MUST NOT broadcast obsolete revision 4 activation for cpA!
    expect(
      bcReceived.some(
        (m: any) => m?.type === 'list-changed' && m?.checkpointRevision === 4 && m?.activeCheckpointId === cpA.id,
      ),
    ).toBe(false);
  });

  // -------------------------------------------------------------------------
  // R8-M09 — Missing restore_source digest disables recovery retry instead of targeting project B
  // -------------------------------------------------------------------------
  it('R8-M09: recovery verification warning without expectedDigest hides/disables retry button', async () => {
    useCheckpointStore.setState({
      drawerOpen: true,
      projectId: 'proj-B',
      verificationFailed: true,
      lastVerificationWarning: {
        checkpointName: 'Recovered workspace',
        isRecovery: true,
        projectId: 'proj-B',
        workspaceGeneration: 2,
        expectedDigest: null,
        expectedUpdatedAt: null,
        message: 'Read verification failed.',
        verification: { verified: false, panels: [] },
      },
    });
    root = createRoot(container);
    await act(async () => { root!.render(<CheckpointDrawer />); });
    expect(document.body.querySelector('[data-testid="checkpoint-retry-restore-button"]')).toBeNull();
  });

  // -------------------------------------------------------------------------
  // R8-M15 — decideServerRecoveryOffer offers dataset-free recovery with selectedFeatures / Hub anchors
  // -------------------------------------------------------------------------
  it('R8-M15: decideServerRecoveryOffer offers dataset-free crash recovery when summary has_work or selected features / hub anchors', () => {
    const decisionFeatures = decideServerRecoveryOffer(
      {
        success: true,
        project_id: 'proj-feat',
        launch: { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' },
        recovery: {
          project_id: 'proj-feat',
          updated_at: new Date().toISOString(),
          boot_id: 'boot-1',
          content_digest: 'dig-feat',
          summary: {
            dataset_count: 0,
            panel_count: 0,
            selected_features_count: 2,
            has_work: true,
          },
        },
        checkpoints_count: 0,
      } as any,
      null,
    );
    expect(decisionFeatures).toBe('recover');

    const decisionHub = decideServerRecoveryOffer(
      {
        success: true,
        project_id: 'proj-hub',
        launch: { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' },
        recovery: {
          project_id: 'proj-hub',
          updated_at: new Date().toISOString(),
          boot_id: 'boot-1',
          content_digest: 'dig-hub',
          summary: {
            dataset_count: 0,
            panel_count: 0,
            hub_anchors_count: 1,
            has_work: true,
          },
        },
        checkpoints_count: 0,
      } as any,
      null,
    );
    expect(decisionHub).toBe('recover');
  });
});
