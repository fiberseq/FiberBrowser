/**
 * Comprehensive frontend regression tests for Checkpoints Phase 2 Review R1 findings:
 * - #4:  restoreById / branchFrom pass protectCheckpointId so safety backup never evicts target
 * - #6:  listCheckpoints() observes generation (never marks unhydrated gen applied); out-of-order refresh ignored
 * - #7:  single-flight hydration deduplicates heartbeat gen-advance + pending hydrate op -> 1 hydrate, 1 Undo reset, 1 ack
 * - #8:  lab-member partitioning of BroadcastChannel (`windowSync`) and tab presence (`tabPresence`)
 * - #9 & #27: unified launch decision (clean restart -> Welcome / fresh discard; same-boot reload -> no false crash;
 *             simultaneous IDB + server recovery protects server snapshot; conditional clearRecoverySnapshot)
 * - #10: failed restore verification warns user, avoids "Matches checkpoint", and retains on-disk recovery
 * - #12: dirty "Return to previous" creates safety backup; missing entry points (GenomeSelector custom FASTA, registryGenomeLoad) guarded
 * - #17: real backend refusal bodies (`incomplete_consensus_export`, `unsupported_unembedded_hub_scan`, `provisional_meta_locus_pool`)
 *        skip non-blocking while `project_storage_quota_exceeded` prompts
 * - #18: updateLimits broadcasts checkpoint list-changed so peer tabs refresh settings
 * - #25: workspace replacement during safety backup cancels destructive action with 409/conflict
 * - #26: durable recovery retries after transient error and watches viewport, excluded reads, and Gallery
 * - #29: out-of-order comparison responses never overwrite the currently selected pair
 * - #30: thumbnail URLs carry canonical workspace param and versioned ?v=<thumbnail_ref>
 * - #32: save checkpoint form draft survives background checkpoints metadata refresh
 * - #33: nonmodal `[role="dialog"]` blocks `C` and `Shift+C` shortcuts
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useBrowserStore } from '../../stores/browserStore';
import { useCheckpointStore, DEFAULT_CHECKPOINT_LIMITS } from '../../stores/checkpointStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useGalleryStore } from '../plots/gallery';
import { useWorkspaceStore } from '../plots/workspace';
import { CheckpointDrawer } from './CheckpointDrawer';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import { useKeyboardShortcuts } from '../../hooks/useKeyboardShortcuts';
import { guardDestructiveAction } from './autoCheckpoint';
import { CrashRecoveryBanner, decideServerRecoveryOffer } from '../../components/controls/CrashRecoveryBanner';
import {
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  observePendingCheckpointOp,
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './restore';
import * as checkpointsApi from '../../api/checkpoints';
import * as sessionApi from '../../api/session';
import * as historyStorage from '../../stores/historyStorage';
import * as launchSession from '../../utils/launchSession';
import * as tabPresence from '../../utils/tabPresence';
import * as referenceApi from '../../api/reference';
import * as datasetsApi from '../../api/datasets';
import { loadRegistryGenome } from '../../utils/registryGenomeLoad';
import { resetSandboxForTests } from '../../utils/sandbox';
import {
  broadcastCheckpointListChanged,
  closeCheckpointSyncChannelForTests,
  currentWorkspaceScope,
  onCheckpointSyncMessage,
} from './windowSync';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<checkpointsApi.CheckpointRecord> = {}): checkpointsApi.CheckpointRecord {
  const id = overrides.id ?? 'cp-r1test01';
  return {
    id,
    project_id: 'proj-r1test01',
    name: 'Checkpoint A',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: 'thumbsha1234',
    content_digest: 'digest-a',
    summary: {
      dataset_count: 1,
      panel_count: 1,
      locus: 'chr19:47514500-47518500',
      datasets: [{ id: 'ds1', label: 'WT', color: '#3b82f6' }],
    },
    logical_bytes: 4000,
    stored_bytes: 1200,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 Review R1 frontend regressions', () => {
  const initialBrowser = useBrowserStore.getState();
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    resetSandboxForTests(null);
    launchSession.resetLaunchInfoForTests();
    launchSession.resetLaunchOfferForTests(true);
    launchSession.setLaunchUi({ deciding: false, offerShown: false, restoring: false, lastSession: null });
    tabPresence.stopTabHeartbeat();
    localStorage.clear();
    delete (window as any).__FIBERBROWSER_LAB__;
    useBrowserStore.setState({
      ...initialBrowser,
      publicMode: false,
      chrom: 'chr19',
      start: 47514500,
      end: 47518500,
      hasFasta: true,
      fastaPath: '/data/custom.fa',
      currentGenome: null,
      datasets: [{ id: 'ds1', label: 'WT', paths: ['/data/wt.bam'], color: '#3b82f6', data_type: 'bam', is_remote: false }] as any,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', subTracks: [] }] as any,
      clusterAssignments: { ds1: { r1: 0 } },
      clusterK: 2,
    } as any);
    useWorkspaceStore.setState({ view: 'browser', plotsTab: 'plot' });
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: true,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      projectId: 'proj-r1test01',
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
    act(() => { root.unmount(); });
    container.remove();
    closeCheckpointSyncChannelForTests();
    tabPresence.stopTabHeartbeat();
    delete (window as any).__FIBERBROWSER_LAB__;
    resetSandboxForTests(null);
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('#4: restoreById and branchFrom pass protectCheckpointId to automatic safety backup', async () => {
    const target = makeRecord({ id: 'cp-auto-target', kind: 'automatic', name: 'Oldest Auto' });
    useCheckpointStore.setState({ checkpoints: [target] });
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: makeRecord({ id: 'cp-backup', kind: 'automatic' }),
      workspace_generation: 1,
      checkpoint_revision: 2,
    });
    vi.spyOn(checkpointsApi, 'restoreCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: target,
      workspace_generation: 2,
      verification: { verified: true, timedOut: false, panels: {} },
      payload: {},
    });
    vi.spyOn(checkpointsApi, 'branchCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: makeRecord({ id: 'cp-branch' }),
      workspace_generation: 3,
      verification: { verified: true, timedOut: false, panels: {} },
      payload: {},
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: target.id,
      workspace_generation: 2,
      checkpoint_revision: 2,
      physical_bytes: 1000,
      checkpoints: [target],
    });

    await useCheckpointStore.getState().restoreById(target.id);
    expect(createSpy).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ kind: 'automatic', protectCheckpointId: 'cp-auto-target' }),
    );

    createSpy.mockClear();
    await useCheckpointStore.getState().branchFrom(target.id, { name: 'My branch' });
    expect(createSpy).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ kind: 'automatic', protectCheckpointId: 'cp-auto-target' }),
    );
  });

  it('#6: listCheckpoints observes generation without advancing applied generation, and out-of-order refresh is ignored', async () => {
    setWorkspaceGeneration(2);
    let resolveSlow!: (v: checkpointsApi.CheckpointListResponse) => void;
    let resolveFast!: (v: checkpointsApi.CheckpointListResponse) => void;
    const listSpy = vi.spyOn(checkpointsApi, 'listCheckpoints')
      .mockImplementationOnce(() => new Promise(r => { resolveSlow = r; }))
      .mockImplementationOnce(() => new Promise(r => { resolveFast = r; }));

    const pSlow = useCheckpointStore.getState().refresh();
    const pFast = useCheckpointStore.getState().refresh();

    // Fast newer response resolves first
    resolveFast({
      success: true,
      project_id: 'proj-new',
      active_checkpoint_id: 'cp-new',
      workspace_generation: 4,
      checkpoint_revision: 10,
      physical_bytes: 500,
      checkpoints: [makeRecord({ id: 'cp-new', name: 'Newest' })],
    });
    await pFast;
    expect(useCheckpointStore.getState().checkpoints[0]?.id).toBe('cp-new');

    // Slow older response resolves afterwards -> MUST be ignored!
    resolveSlow({
      success: true,
      project_id: 'proj-old',
      active_checkpoint_id: 'cp-old',
      workspace_generation: 2,
      checkpoint_revision: 3,
      physical_bytes: 100,
      checkpoints: [makeRecord({ id: 'cp-old', name: 'Stale' })],
    });
    await pSlow;
    expect(useCheckpointStore.getState().checkpoints[0]?.id).toBe('cp-new');
    expect(useCheckpointStore.getState().checkpointRevision).toBe(10);
    expect(listSpy).toHaveBeenCalledTimes(2);

    // Direct listCheckpoints HTTP response with higher generation only OBSERVES it (never marks applied!)
    vi.restoreAllMocks();
    setWorkspaceGeneration(2);
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: null,
      workspace_generation: 5,
      checkpoint_revision: 12,
      physical_bytes: 100,
      checkpoints: [],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));

    await checkpointsApi.listCheckpoints();
    expect(getWorkspaceGeneration()).toBe(2);
    expect(getObservedWorkspaceGeneration()).toBe(5);
  });

  it('#7: single heartbeat carrying gen advance + pending hydrate op hydrates ONCE and acknowledges ONCE', async () => {
    setWorkspaceGeneration(1);
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: 'cp-2',
      workspace_generation: 2,
      checkpoint_revision: 2,
      physical_bytes: 100,
      checkpoints: [],
    });
    const fetchHydrationSpy = vi.spyOn(checkpointsApi, 'getWorkspaceHydration').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      checkpoint: { id: 'cp-2', name: 'Gen 2' },
    });
    const hydrateSpy = vi.spyOn(sessionApi, 'hydrateServerImportResult').mockResolvedValue({ success: true } as any);
    const ackSpy = vi.spyOn(checkpointsApi, 'acknowledgeBrowserRestore').mockResolvedValue(undefined);

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }

    await act(async () => {
      root.render(<BridgeHost />);
      await new Promise(r => setTimeout(r, 10));
    });

    // Simulate one heartbeat delivering both workspace_generation=2 and pending_checkpoint_op
    await act(async () => {
      observeWorkspaceGeneration(2);
      observePendingCheckpointOp({ op_id: 'op-hyd-2', type: 'hydrate', workspace_generation: 2 });
      await new Promise(r => setTimeout(r, 30));
    });

    expect(fetchHydrationSpy).toHaveBeenCalledTimes(1);
    expect(hydrateSpy).toHaveBeenCalledTimes(1);
    expect(ackSpy).toHaveBeenCalledTimes(1);
    expect(ackSpy).toHaveBeenCalledWith(expect.objectContaining({ op_id: 'op-hyd-2', workspace_generation: 2 }));
  });

  it('#8: lab-member partitioning isolates BroadcastChannel and tabPresence between members A and B', () => {
    (window as any).__FIBERBROWSER_LAB__ = { user: 'alice', role: 'member', auth: 'accounts', anonymous: false, jobs: false };
    expect(currentWorkspaceScope()).toBe('lab:alice:main');

    const receivedByAlice: unknown[] = [];
    const unsubAlice = onCheckpointSyncMessage(m => receivedByAlice.push(m));

    // Member B sends on bob's channel -> Alice MUST NOT receive it
    const bobChannel = new BroadcastChannel('fiberbrowser:ckpt:sync:lab:bob:main');
    bobChannel.postMessage({
      type: 'list-changed',
      workspaceScope: 'lab:bob:main',
      senderWindowId: 'win-bob',
      projectId: 'proj-bob',
    });
    expect(receivedByAlice).toHaveLength(0);
    bobChannel.close();
    unsubAlice();

    // Tab presence: Alice beats under boot-1; Bob on same server boot-1 does NOT see Alice as a live tab!
    tabPresence.startTabHeartbeat('boot-lab-1');
    (window as any).__FIBERBROWSER_LAB__ = { user: 'bob', role: 'member', auth: 'accounts', anonymous: false, jobs: false };
    expect(tabPresence.otherTabLive('boot-lab-1')).toBe(false);
    // Anonymous visitor gets no live tab visibility or broadcast channel
    (window as any).__FIBERBROWSER_LAB__ = { user: null, role: null, auth: 'accounts', anonymous: true, jobs: false };
    expect(tabPresence.otherTabLive('boot-lab-1')).toBe(false);
    broadcastCheckpointListChanged({ checkpointRevision: 99 }); // no-op for anonymous
  });

  it('#9 & #27: unified launch decision classifies clean restart, crash restart, same-boot reload, and protects server recovery when IDB is dismissed', async () => {
    const recBase: checkpointsApi.CheckpointRecoveryStatus = {
      success: true,
      project_id: 'proj-srv01',
      launch: { boot_id: 'boot-2', previous_exit: 'clean', previous_boot_id: 'boot-1' },
      checkpoints_count: 1,
      projects: [],
      recovery: {
        project_id: 'proj-srv01',
        updated_at: new Date(Date.now() - 30_000).toISOString(),
        boot_id: 'boot-1',
        content_digest: 'dig-srv-1',
        summary: { dataset_count: 0, catalog_count: 2, has_work: true },
      },
    };

    // 1) Clean restart with preference 'ask' -> 'reopen' (Welcome), NOT crash banner!
    expect(decideServerRecoveryOffer(recBase, { boot_id: 'boot-2', previous_exit: 'clean', previous_boot_id: 'boot-1' }, { preference: 'ask' })).toBe('reopen');
    // 2) Clean restart with preference 'fresh' -> 'discard'
    expect(decideServerRecoveryOffer(recBase, { boot_id: 'boot-2', previous_exit: 'clean', previous_boot_id: 'boot-1' }, { preference: 'fresh' })).toBe('discard');
    // 3) Same-boot reload even when previous_exit === 'crash' -> null (not a crash of this run!)
    const sameBoot = {
      ...recBase,
      recovery: { ...recBase.recovery!, boot_id: 'boot-2' },
    };
    expect(decideServerRecoveryOffer(sameBoot, { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' })).toBeNull();
    // 4) Earlier-run snapshot after crash (even dataset-free catalog work!) -> 'recover'
    expect(decideServerRecoveryOffer(recBase, { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' })).toBe('recover');

    // 5) Simultaneous IDB + server recovery: IDB banner shows first, serverRecoveryOfferActive stays TRUE,
    // and dismissing IDB does NOT delete server recovery — instead reveals server recovery for explicit user decision!
    useBrowserStore.setState({ datasets: [], panels: [] } as any);
    vi.spyOn(datasetsApi, 'getDatasets').mockResolvedValue({ datasets: [] } as any);
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue({
      timestamp: Date.now() - 20_000,
      acted: true,
      bootId: 'boot-1',
      state: { datasets: [{ id: 'd1', label: 'A', paths: ['/a.bam'] }] } as any,
    });
    vi.spyOn(historyStorage, 'clearAutoSave').mockResolvedValue(undefined);
    vi.spyOn(launchSession, 'getLaunchInfo').mockResolvedValue({
      boot_id: 'boot-2',
      previous_exit: 'crash',
      previous_boot_id: 'boot-1',
    });
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue({
      ...recBase,
      launch: { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' },
    });
    const clearRecSpy = vi.spyOn(checkpointsApi, 'clearRecoverySnapshot').mockResolvedValue({ success: true });

    await act(async () => {
      root.render(<CrashRecoveryBanner />);
      await new Promise(r => setTimeout(r, 40));
    });

    // IDB banner visible, AND server recovery is STILL protected from overwrite!
    expect(container.querySelector('[data-testid="crash-recovery-banner"]')).not.toBeNull();
    expect(useCheckpointStore.getState().serverRecoveryOfferActive).toBe(true);

    // Dismissing IDB banner MUST NOT call clearRecoverySnapshot; server recovery banner appears next!
    const dismissBtns = Array.from(container.querySelectorAll('button')).filter(b => b.textContent?.trim() === 'Dismiss');
    await act(async () => {
      dismissBtns[0].click();
      await new Promise(r => setTimeout(r, 20));
    });
    expect(clearRecSpy).not.toHaveBeenCalled();
    expect(container.querySelector('[data-testid="server-recovery-banner"]')).not.toBeNull();
  });

  it('#10: failed restore verification warns user, omits Matches checkpoint, and retains on-disk recovery', async () => {
    const cp = makeRecord({ id: 'cp-verfail', name: 'Clustered' });
    useCheckpointStore.setState({ drawerOpen: true, checkpoints: [cp] });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: cp.id,
      workspace_generation: 3,
      checkpoint_revision: 3,
      physical_bytes: 1000,
      checkpoints: [cp],
    });
    vi.spyOn(checkpointsApi, 'restoreCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: cp,
      workspace_generation: 3,
      verification: {
        verified: false,
        timedOut: false,
        panels: {
          ds1: {
            panelKey: 'ds1',
            datasetId: 'ds1',
            expectedCount: 10,
            actualCount: 8,
            membershipMatch: false,
            orderMatch: false,
            exactMatch: false,
            missingIds: ['r9', 'r10'],
            extraIds: [],
          },
        },
      },
      payload: {},
    });

    await act(async () => { root.render(<CheckpointDrawer />); });
    const ok = await act(async () => useCheckpointStore.getState().restoreById(cp.id, { skipAutoBackup: true }));
    expect(ok).toBe(false);
    expect(useCheckpointStore.getState().verificationFailed).toBe(true);
    expect(document.body.querySelector('[data-testid="checkpoint-verification-warning"]')).not.toBeNull();
    expect(document.body.querySelector('[data-testid="checkpoint-verification-incomplete-badge"]')).not.toBeNull();
    expect(document.body.querySelector('[data-testid="checkpoints-drawer"]')?.textContent).not.toContain('Matches checkpoint');

    // Crash recovery with verification failure MUST NOT clear on-disk recovery!
    useBrowserStore.setState({ datasets: [], panels: [] } as any);
    vi.spyOn(datasetsApi, 'getDatasets').mockResolvedValue({ datasets: [] } as any);
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);
    vi.spyOn(launchSession, 'getLaunchInfo').mockResolvedValue({
      boot_id: 'boot-2',
      previous_exit: 'crash',
      previous_boot_id: 'boot-1',
    });
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue({
      success: true,
      project_id: 'proj-rec-keep',
      launch: { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' },
      checkpoints_count: 0,
      projects: [],
      recovery: {
        project_id: 'proj-rec-keep',
        updated_at: new Date().toISOString(),
        boot_id: 'boot-1',
        content_digest: 'dig-keep',
        summary: { dataset_count: 1, panel_count: 1 },
      },
    });
    vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot').mockResolvedValue({
      success: true,
      project_id: 'proj-rec-keep',
      workspace_generation: 4,
      verification: { verified: false, timedOut: true, panels: {} },
      payload: {},
    });
    const clearRecSpy = vi.spyOn(checkpointsApi, 'clearRecoverySnapshot').mockResolvedValue({ success: true });

    await act(async () => {
      root.render(<CrashRecoveryBanner />);
      await new Promise(r => setTimeout(r, 30));
    });
    await act(async () => {
      (container.querySelector('[data-testid="server-recovery-restore-button"]') as HTMLButtonElement).click();
      await new Promise(r => setTimeout(r, 20));
    });
    expect(clearRecSpy).not.toHaveBeenCalled();
  });

  it('#12: registryGenomeLoad guards custom-FASTA replacement, and dirty Return to previous saves backup', async () => {
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValue(
      Object.assign(new Error('Quota exceeded'), { code: 'project_storage_quota_exceeded', category: 'storage' }),
    );
    const loadGenomeSpy = vi.spyOn(referenceApi, 'loadGenome').mockResolvedValue({ success: true } as any);

    await act(async () => { root.render(<CheckpointDrawer />); });
    // Launch registryGenomeLoad when hasFasta=true, currentGenome=null -> prompts and cancels!
    const loadPromise = loadRegistryGenome('hg38');
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });
    expect(createSpy).toHaveBeenCalled();
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    act(() => { useCheckpointStore.getState().resolveAutoFailurePrompt(false); });
    const res = await loadPromise;
    expect(res.success).toBe(false);
    expect(loadGenomeSpy).not.toHaveBeenCalled();

    // Dirty "Return to previous experiment" must pass skipAutoBackup: false (trigger backup!)
    const prev = makeRecord({ id: 'cp-prev', name: 'Prev' });
    const curr = makeRecord({ id: 'cp-curr', name: 'Curr' });
    useCheckpointStore.setState({
      drawerOpen: true,
      checkpoints: [prev, curr],
      activeCheckpointId: curr.id,
      previousCheckpointId: prev.id,
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 2,
    });
    const restoreSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreById').mockResolvedValue(true);
    await act(async () => { root.render(<CheckpointDrawer />); });
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-return-previous-button"]') as HTMLButtonElement).click();
    });
    expect(restoreSpy).toHaveBeenCalledWith('cp-prev', { skipAutoBackup: false });
  });

  it('#17: explicit opt-out skips cleanly while unsupported Phase 3 refusals & storage quota pause for consent (R8-H09)', async () => {
    await act(async () => { root.render(<CheckpointDrawer />); });

    // Explicit opt-out skips silently
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
      Object.assign(new Error('Automatic checkpoints disabled'), { code: 'auto_checkpoints_disabled', category: 'storage' }),
    );
    const optOutProceed = await guardDestructiveAction({
      reason: 'before_session_replace',
      name: 'Before replace',
      actionLabel: 'replace session',
    });
    expect(optOutProceed).toBe(true);
    expect(useCheckpointStore.getState().autoFailurePrompt).toBeNull();

    // Unsupported Phase 3 refusals & active jobs MUST pause for informed consent (Design §8.5)
    for (const [code, category] of [
      ['incomplete_consensus_export', 'unsupported'],
      ['unsupported_unembedded_hub_scan', 'unsupported'],
      ['provisional_meta_locus_pool', 'unsupported'],
      ['unsupported_live_lift', 'unsupported'],
      ['active_jobs_running', 'active_job'],
    ]) {
      vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
        Object.assign(new Error(`Refused: ${code}`), { code, category }),
      );
      const consentPromise = guardDestructiveAction({
        reason: 'before_session_replace',
        name: 'Before replace',
        actionLabel: 'replace session',
      });
      await act(async () => { await new Promise(r => setTimeout(r, 20)); });
      expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
      expect(useCheckpointStore.getState().autoFailurePrompt?.code).toBe(code);
      act(() => { useCheckpointStore.getState().resolveAutoFailurePrompt(true); });
      expect(await consentPromise).toBe(true);
    }

    // Storage quota refusal MUST pause and prompt!
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
      Object.assign(new Error('Storage full'), { code: 'project_storage_quota_exceeded', category: 'storage' }),
    );
    const blockedPromise = guardDestructiveAction({
      reason: 'before_session_replace',
      name: 'Before replace',
      actionLabel: 'replace session',
    });
    await act(async () => { await new Promise(r => setTimeout(r, 20)); });
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    act(() => { useCheckpointStore.getState().resolveAutoFailurePrompt(false); });
    expect(await blockedPromise).toBe(false);
  });

  it('#18: updateLimits broadcasts list-changed to peer windows', async () => {
    const received: unknown[] = [];
    const peer = new BroadcastChannel('fiberbrowser:ckpt:sync:main');
    peer.onmessage = ev => received.push(ev.data);

    vi.spyOn(checkpointsApi, 'updateCheckpointSettings').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      limits: { ...DEFAULT_CHECKPOINT_LIMITS, max_auto_checkpoints: 5 },
      physical_bytes: 1200,
      evicted_ids: [],
      checkpoint_revision: 9,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 9,
      physical_bytes: 1200,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS, max_auto_checkpoints: 5 },
      checkpoints: [],
    });

    await useCheckpointStore.getState().updateLimits({ max_auto_checkpoints: 5 });
    await new Promise(r => setTimeout(r, 20));
    expect(received.some((m: any) => m?.type === 'list-changed' && m?.checkpointRevision === 9)).toBe(true);
    peer.close();
  });

  it('#25: stale workspace replacement during safety backup cancels action without proceed-without-protection prompt', async () => {
    setWorkspaceGeneration(1);
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
      Object.assign(new Error('Workspace was replaced'), { code: 'workspace_replaced', status: 409 }),
    );
    const proceed1 = await guardDestructiveAction({
      reason: 'before_dataset_merge',
      name: 'Before merge',
      actionLabel: 'merge datasets',
    });
    expect(proceed1).toBe(false);
    expect(useCheckpointStore.getState().autoFailurePrompt).toBeNull();

    // Even if backup succeeds, a generation change mid-flight cancels the destructive action!
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockImplementationOnce(async () => {
      setWorkspaceGeneration(2);
      return {
        success: true,
        checkpoint: makeRecord({ id: 'cp-mid' }),
        workspace_generation: 2,
        checkpoint_revision: 4,
      };
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: null,
      workspace_generation: 2,
      checkpoint_revision: 4,
      physical_bytes: 100,
      checkpoints: [],
    });
    setWorkspaceGeneration(1);
    const proceed2 = await guardDestructiveAction({
      reason: 'before_dataset_merge',
      name: 'Before merge',
      actionLabel: 'merge datasets',
    });
    expect(proceed2).toBe(false);
    expect(useCheckpointStore.getState().error?.code).toBe('workspace_replaced');
  });

  it('#26: durable recovery retries after transient error and watches excluded reads & Gallery', async () => {
    vi.useFakeTimers();
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r1test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      checkpoints: [],
    });
    const saveRecSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot')
      .mockRejectedValueOnce(new Error('transient network failure'))
      .mockResolvedValue({ success: true, project_id: 'proj-r1test01' });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }

    await act(async () => { root.render(<BridgeHost />); });

    // Mutate excludedReadIds (no browserStore dataset change!)
    act(() => {
      useReadActionsStore.setState({ excludedReadIds: { ds1: new Set(['r1']) } } as any);
    });
    // Advance past 15s debounce -> first attempt fails
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(saveRecSpy).toHaveBeenCalledTimes(1);

    // Advance past 5s backoff -> retries automatically while idle and succeeds!
    await act(async () => { await vi.advanceTimersByTimeAsync(5_500); });
    expect(saveRecSpy).toHaveBeenCalledTimes(2);

    // Mutate Gallery -> schedules durable recovery too
    act(() => {
      useGalleryStore.setState(s => ({ ...s, entries: [{ id: 'g1', status: 'kept' } as any] }));
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(saveRecSpy).toHaveBeenCalledTimes(3);
  });

  it('#29: out-of-order comparison responses never populate wrong selected pair', async () => {
    let resolveAB!: (v: { success: boolean; comparison: checkpointsApi.CheckpointComparison }) => void;
    let resolveAC!: (v: { success: boolean; comparison: checkpointsApi.CheckpointComparison }) => void;
    vi.spyOn(checkpointsApi, 'compareCheckpoints')
      .mockImplementationOnce(() => new Promise(r => { resolveAB = r; }))
      .mockImplementationOnce(() => new Promise(r => { resolveAC = r; }));

    useCheckpointStore.setState({ compareLeftId: 'A', compareRightId: 'B' });
    const pAB = useCheckpointStore.getState().runCompare('A', 'B');
    useCheckpointStore.setState({ compareLeftId: 'A', compareRightId: 'C' });
    const pAC = useCheckpointStore.getState().runCompare('A', 'C');

    resolveAC({
      success: true,
      comparison: {
        left: { id: 'A', name: 'A', created_at: '', kind: 'manual' },
        right: { id: 'C', name: 'C', created_at: '', kind: 'manual' },
        identical: false,
        changed_count: 1,
        rows: [],
      },
    });
    await pAC;
    expect(useCheckpointStore.getState().comparison?.right.id).toBe('C');

    // Slow A/B resolves late -> MUST NOT overwrite A/C!
    resolveAB({
      success: true,
      comparison: {
        left: { id: 'A', name: 'A', created_at: '', kind: 'manual' },
        right: { id: 'B', name: 'B', created_at: '', kind: 'manual' },
        identical: true,
        changed_count: 0,
        rows: [],
      },
    });
    await pAB;
    expect(useCheckpointStore.getState().comparison?.right.id).toBe('C');
  });

  it('#30: checkpointThumbnailUrl carries canonical workspace param and versioned ?v= ref', () => {
    resetSandboxForTests('ws-1234567890abcdef');
    const url = checkpointsApi.checkpointThumbnailUrl('cp-1', 'sha256thumb99');
    expect(url).toContain('/api/checkpoints/cp-1/thumbnail');
    expect(url).toContain('v=sha256thumb99');
    expect(url).toContain('sandbox=ws-1234567890abcdef');
  });

  it('#32: save checkpoint form draft survives background checkpoint list refresh', async () => {
    useCheckpointStore.setState({
      drawerOpen: true,
      createFormOpen: true,
      checkpoints: [makeRecord({ id: 'cp-1' })],
    });
    await act(async () => { root.render(<CheckpointDrawer />); });

    const nameInput = document.body.querySelector('[data-testid="checkpoint-name-input"]') as HTMLInputElement;
    const descInput = document.body.querySelector('[data-testid="checkpoint-description-input"]') as HTMLInputElement;
    expect(nameInput).not.toBeNull();

    // User edits draft name & description
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
      setter.call(nameInput, 'My careful draft');
      nameInput.dispatchEvent(new Event('input', { bubbles: true }));
      setter.call(descInput, 'Important note');
      descInput.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(nameInput.value).toBe('My careful draft');
    expect(descInput.value).toBe('Important note');

    // Background refresh updates checkpoints array -> draft MUST survive!
    await act(async () => {
      useCheckpointStore.setState({
        checkpoints: [makeRecord({ id: 'cp-1' }), makeRecord({ id: 'cp-2', name: 'Peer saved' })],
      });
    });
    expect((document.body.querySelector('[data-testid="checkpoint-name-input"]') as HTMLInputElement).value).toBe('My careful draft');
    expect((document.body.querySelector('[data-testid="checkpoint-description-input"]') as HTMLInputElement).value).toBe('Important note');
  });

  it('#33: nonmodal role="dialog" suppresses C and Shift+C shortcuts', async () => {
    function ShortcutHost() {
      useKeyboardShortcuts({});
      return <div role="dialog" data-testid="nonmodal-popover">Panel tracks</div>;
    }

    await act(async () => { root.render(<ShortcutHost />); });
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'C', shiftKey: true, bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(false);
    expect(useCheckpointStore.getState().createFormOpen).toBe(false);

    // Once dialog is hidden, C works again!
    const dlg = container.querySelector('[data-testid="nonmodal-popover"]') as HTMLElement;
    dlg.setAttribute('aria-hidden', 'true');
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(true);
  });
});
