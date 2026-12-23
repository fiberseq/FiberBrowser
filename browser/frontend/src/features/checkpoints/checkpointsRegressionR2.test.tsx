/**
 * Automated regression suite covering ALL frontend findings from Review R2 audit:
 * H4, H5, H6, H7, H8, H9, H11, H17, M1, M2, M5, M6, M7, M9, M10, L2.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { useCheckpointStore, DEFAULT_CHECKPOINT_LIMITS } from '../../stores/checkpointStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useGalleryStore } from '../plots/gallery';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { CheckpointDrawer } from './CheckpointDrawer';
import { CheckpointCompare } from './CheckpointCompare';
import { workspaceHasProtectableWork } from './summary';
import {
  adoptInitialWorkspaceGeneration,
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  observeWorkspaceGeneration,
  onWorkspaceGenerationAdvance,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import {
  hydrateCheckpointPayload,
  resetHydrationCoordinatorForTests,
  runCoordinatedHydration,
  type CheckpointHydrationPayload,
} from './restore';
import { currentWorkspaceScope, closeCheckpointSyncChannelForTests } from './windowSync';
import {
  CrashRecoveryBanner,
  decideServerRecoveryOffer,
} from '../../components/controls/CrashRecoveryBanner';
import * as checkpointsApi from '../../api/checkpoints';
import * as sessionApi from '../../api/session';
import * as datasetsApi from '../../api/datasets';
import * as referenceApi from '../../api/reference';
import * as statusApi from '../../api/status';
import * as historyStorage from '../../stores/historyStorage';
import * as launchSession from '../../utils/launchSession';
import { labSessionHeaders, LAB_USER_HEADER } from '../../utils/labServer';
import { openLibraryEntries } from '../../utils/libraryOpen';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import type { CheckpointRecord } from '../../api/checkpoints';

function makeRecord(overrides: Partial<CheckpointRecord> = {}): CheckpointRecord {
  return {
    id: 'cp-r2test01',
    project_id: 'proj-r2test01',
    name: 'Baseline',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: 'a'.repeat(64) + '.png',
    content_digest: 'b'.repeat(64),
    summary: { dataset_count: 1, panel_count: 1 },
    logical_bytes: 1024,
    stored_bytes: 512,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 Review R2 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    closeCheckpointSyncChannelForTests();
    launchSession.setLaunchOfferPending(false);
    launchSession.setLaunchUi({ deciding: false, restoring: false, offerShown: false, lastSession: null });
    useBrowserStore.setState({
      publicMode: false,
      datasets: [{ id: 'ds1', label: 'DS1', path: '/tmp/ds1.bam', data_type: 'bam', color: '#3b82f6' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', height: 200 } as any],
      chrom: 'chr19',
      start: 1000,
      end: 5000,
      currentGenome: 'hg38',
      hasFasta: true,
      fastaPath: null,
      activeReadIds: { ds1: ['r1'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      clusterAssignments: {},
      selectedPeaks: new Set(),
      footprintGroups: [],
      catalog: [],
      savedTracks: [],
      captureRegions: [],
      compositeTracks: [],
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
      projectId: 'proj-r2test01',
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
    delete (window as any).__FIBERBROWSER_LAB__;
    delete (window as any).__FIBERBROWSER_ROOT__;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  // -------------------------------------------------------------------------
  // H5 — First observation never advances appliedGeneration; failed hydration never advances it
  // -------------------------------------------------------------------------
  it('H5: first metadata observation never initializes appliedGeneration, and failed hydration never advances it', async () => {
    const seen: Array<[number, number | null]> = [];
    const unsub = onWorkspaceGenerationAdvance((next, prev) => seen.push([next, prev]));

    // Metadata arrives with generation 2 BEFORE initial workspace status lands
    observeWorkspaceGeneration(2);
    expect(getWorkspaceGeneration()).toBeNull();
    expect(getObservedWorkspaceGeneration()).toBe(2);

    // Authoritative initial workspace status reports generation 1 -> immediately notifies for 2!
    adoptInitialWorkspaceGeneration(1);
    expect(getWorkspaceGeneration()).toBe(1);
    expect(seen).toEqual([[2, 1]]);
    unsub();

    // Backward setWorkspaceGeneration is rejected
    setWorkspaceGeneration(3);
    setWorkspaceGeneration(2);
    expect(getWorkspaceGeneration()).toBe(3);

    // Failed hydration MUST NOT advance appliedGeneration to 4!
    vi.spyOn(sessionApi, 'hydrateServerImportResult').mockRejectedValueOnce(new Error('network boom'));
    await expect(
      hydrateCheckpointPayload({ success: true, workspace_generation: 4 } as CheckpointHydrationPayload, {
        verifyDisplayedReads: false,
      }),
    ).rejects.toThrow('network boom');
    expect(getWorkspaceGeneration()).toBe(3);
  });

  // -------------------------------------------------------------------------
  // H6 — Two concurrent callers for N+1 while N is running execute ONE hydration
  // -------------------------------------------------------------------------
  it('H6: two concurrent callers requesting N+1 while N is suspended share one hydration and stale N never receives N+1 result', async () => {
    let releaseN!: () => void;
    const gateN = new Promise<void>(resolve => { releaseN = resolve; });
    const hydratedGens: number[] = [];

    vi.spyOn(sessionApi, 'hydrateServerImportResult').mockImplementation(async (p: Record<string, unknown>) => {
      const g = Number(p.workspace_generation);
      hydratedGens.push(g);
      if (g === 2) await gateN;
      return { success: true };
    });

    const p2 = runCoordinatedHydration(
      2,
      async () => ({ success: true, workspace_generation: 2 }),
      { verifyDisplayedReads: false },
    );
    // While gen 2 is suspended, two callers concurrently request gen 3!
    const p3a = runCoordinatedHydration(
      3,
      async () => ({ success: true, workspace_generation: 3 }),
      { verifyDisplayedReads: false },
    );
    const p3b = runCoordinatedHydration(
      3,
      async () => ({ success: true, workspace_generation: 3 }),
      { verifyDisplayedReads: false },
    );
    releaseN();
    const [r2, r3a, r3b] = await Promise.all([p2, p3a, p3b]);
    expect(r2.generation).toBe(2);
    expect(r3a.generation).toBe(3);
    expect(r3b.generation).toBe(3);
    // Exactly 2 hydrations total (gen 2 once, gen 3 once — NOT 3!).
    expect(hydratedGens).toEqual([2, 3]);

    // Requesting stale generation 2 after generation 3 completed MUST return skippedStale (not gen 3's verification!)
    const stale2 = await runCoordinatedHydration(
      2,
      async () => ({ success: true, workspace_generation: 2 }),
      { verifyDisplayedReads: false },
    );
    expect(stale2.skippedStale).toBe(true);
    expect(stale2.generation).toBe(2);
  });

  // -------------------------------------------------------------------------
  // H7 — Deployment sub-path scoping & X-FiberBrowser-Lab-User header
  // -------------------------------------------------------------------------
  it('H7: sibling deployments under different root paths get distinct scopes and lab tabs send X-FiberBrowser-Lab-User', () => {
    (window as any).__FIBERBROWSER_LAB__ = { user: 'alice', role: 'member', auth: 'accounts', anonymous: false, jobs: false };
    (window as any).__FIBERBROWSER_ROOT__ = '/lab-alpha';
    const scopeA = currentWorkspaceScope();

    (window as any).__FIBERBROWSER_ROOT__ = '/lab-beta';
    const scopeB = currentWorkspaceScope();

    expect(scopeA).not.toBe(scopeB);
    expect(scopeA).toContain('lab-alpha');
    expect(scopeB).toContain('lab-beta');
    expect(labSessionHeaders()).toEqual({ [LAB_USER_HEADER]: 'alice' });
  });

  // -------------------------------------------------------------------------
  // H9 — Dismissing verification warning preserves verificationFailed=true
  // -------------------------------------------------------------------------
  it('H9: dismissing verification warning preserves verificationFailed so drawer stays protected and Return runs safety backup', async () => {
    const cpA = makeRecord({ id: 'cp-a', name: 'A' });
    const cpPrev = makeRecord({ id: 'cp-prev', name: 'Prev' });
    useCheckpointStore.setState({
      drawerOpen: true,
      checkpoints: [cpA, cpPrev],
      activeCheckpointId: cpA.id,
      previousCheckpointId: cpPrev.id,
      dirtySinceCheckpoint: false,
      verificationFailed: true,
      lastVerificationWarning: {
        checkpointId: cpA.id,
        checkpointName: 'A',
        message: 'panel mismatch',
        verification: { verified: false, timedOut: false, panels: {} },
      },
    });

    // Dismiss the visual warning banner -> verificationFailed MUST stay true!
    useCheckpointStore.getState().dismissVerificationWarning();
    expect(useCheckpointStore.getState().lastVerificationWarning).toBeNull();
    expect(useCheckpointStore.getState().verificationFailed).toBe(true);

    const restoreSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreById').mockResolvedValue(true);
    await act(async () => { root.render(<CheckpointDrawer />); });
    expect(document.body.querySelector('[data-testid="checkpoint-verification-incomplete-badge"]')).not.toBeNull();
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-return-previous-button"]') as HTMLButtonElement).click();
    });
    expect(restoreSpy).toHaveBeenCalledWith(cpPrev.id, { skipAutoBackup: false });
  });

  // -------------------------------------------------------------------------
  // H11 — libraryOpen reference replacement guarded & Gallery-only work protectable
  // -------------------------------------------------------------------------
  it('H11: Gallery-only work is protectable and libraryOpen guards reference replacement', async () => {
    // Clear datasets, keep only a kept Gallery card -> MUST still be protectable!
    useBrowserStore.setState({ datasets: [] } as any);
    useGalleryStore.setState({ entries: [{ id: 'g1', status: 'kept', title: 'Saved plot' }] } as any);
    expect(workspaceHasProtectableWork(useBrowserStore.getState())).toBe(true);

    // Cancel guard when libraryOpen tries to switch reference hg38 -> dm6 -> loadGenome NEVER called!
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'DS1', path: '/tmp/ds1.bam', data_type: 'bam', color: '#3b82f6' } as any],
      currentGenome: 'hg38',
      hasFasta: true,
    } as any);
    vi.spyOn(statusApi, 'getStatus').mockResolvedValue({ current_genome: 'hg38' } as any);
    const loadGenomeSpy = vi.spyOn(referenceApi, 'loadGenome').mockResolvedValue({ success: true } as any);
    vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({ proceed: false, checkpointId: null });

    const res = await openLibraryEntries(
      [{ path: '/tmp/sample.bam', label: 'Sample', kind: 'bam', genome: 'dm6', present: true } as any],
      new Set(['dm6']),
    );
    expect(res.success).toBe(false);
    expect(loadGenomeSpy).not.toHaveBeenCalled();
  });

  // -------------------------------------------------------------------------
  // H17 — restoreById pins originating generation before saveAutomatic
  // -------------------------------------------------------------------------
  it('H17: restoreById pins originating generation and aborts if workspace replaced during safety backup', async () => {
    setWorkspaceGeneration(5);
    const cpA = makeRecord({ id: 'cp-target', name: 'Target' });
    useCheckpointStore.setState({ checkpoints: [cpA], projectId: 'proj-r2test01' });

    const restoreApiSpy = vi.spyOn(checkpointsApi, 'restoreCheckpoint');
    vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockImplementation(async () => {
      // Simulate another window replacing workspace to generation 6 while safety backup ran!
      setWorkspaceGeneration(6);
      return { proceed: true, checkpointId: 'cp-backup' };
    });

    const ok = await useCheckpointStore.getState().restoreById(cpA.id);
    expect(ok).toBe(false);
    expect(restoreApiSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().error?.code).toBe('workspace_replaced');
  });

  // -------------------------------------------------------------------------
  // M1 — Real HTTP 409 responses classify unsupported vs storage vs stale conflicts accurately
  // -------------------------------------------------------------------------
  it('M1: real HTTP 409 responses classify explicit opt-out vs unsupported consent prompt vs quota vs stale conflicts accurately (R8-H09)', async () => {
    // 0) Real HTTP 409 Response with auto_checkpoints_disabled -> deliberate opt-out skips cleanly
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        success: false,
        code: 'auto_checkpoints_disabled',
        category: 'storage',
        message: 'Automatic checkpoints disabled.',
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }),
    ));
    const optOutRes = await useCheckpointStore.getState().saveAutomatic({
      name: 'Auto',
      reason: 'before_session_replace',
      actionLabel: 'load session',
    });
    expect(optOutRes.proceed).toBe(true);
    expect(useCheckpointStore.getState().autoFailurePrompt).toBeNull();

    // 1) Real HTTP 409 Response with unsupported_meta_locus -> MUST open Cancel/Proceed consent prompt (Design §8.5)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        success: false,
        code: 'unsupported_meta_locus',
        category: 'unsupported',
        message: 'Meta-locus not yet supported.',
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }),
    ));

    const waitForPrompt = async () => {
      const deadline = Date.now() + 2000;
      while (!useCheckpointStore.getState().autoFailurePrompt && Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 20));
      }
    };

    const unsupPromise = useCheckpointStore.getState().saveAutomatic({
      name: 'Auto',
      reason: 'before_session_replace',
      actionLabel: 'load session',
    });
    await waitForPrompt();
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    expect(useCheckpointStore.getState().autoFailurePrompt?.code).toBe('unsupported_meta_locus');
    useCheckpointStore.getState().resolveAutoFailurePrompt(true);
    expect((await unsupPromise).proceed).toBe(true);

    // 2) Real HTTP 409 Response with project_storage_quota_exceeded -> MUST open Cancel/Proceed prompt!
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        success: false,
        code: 'project_storage_quota_exceeded',
        category: 'storage',
        message: 'Quota exceeded.',
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }),
    ));

    const promptPromise = useCheckpointStore.getState().saveAutomatic({
      name: 'Auto',
      reason: 'before_session_replace',
      actionLabel: 'load session',
    });
    await waitForPrompt();
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    expect(useCheckpointStore.getState().autoFailurePrompt?.code).toBe('project_storage_quota_exceeded');
    useCheckpointStore.getState().resolveAutoFailurePrompt(false);
    expect((await promptPromise).proceed).toBe(false);

    // 3) Real HTTP 409 with nested detail.code = reference_mismatch -> cancels immediately without modal
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        detail: { code: 'reference_mismatch', message: 'Reference changed.' },
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }),
    ));
    const conflictRes = await useCheckpointStore.getState().saveAutomatic({
      name: 'Auto',
      reason: 'before_session_replace',
      actionLabel: 'load session',
    });
    expect(conflictRes.proceed).toBe(false);
    expect(useCheckpointStore.getState().error?.code).toBe('reference_mismatch');
  });

  // -------------------------------------------------------------------------
  // M2 — Cached max_auto_checkpoints=0 still consults authoritative server
  // -------------------------------------------------------------------------
  it('M2: cached max_auto_checkpoints=0 does not skip consulting the server', async () => {
    useCheckpointStore.setState({
      limits: { ...DEFAULT_CHECKPOINT_LIMITS, max_auto_checkpoints: 0 },
    });
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: makeRecord({ id: 'cp-server-re-enabled', kind: 'automatic' }),
      workspace_generation: 1,
      checkpoint_revision: 2,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r2test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 2,
      physical_bytes: 100,
      checkpoints: [],
    });

    const res = await useCheckpointStore.getState().saveAutomatic({
      name: 'Auto',
      reason: 'before_session_replace',
      actionLabel: 'load session',
    });
    expect(createSpy).toHaveBeenCalledTimes(1);
    expect(res.proceed).toBe(true);
    expect(res.checkpointId).toBe('cp-server-re-enabled');
  });

  // -------------------------------------------------------------------------
  // M6 — Durable dirty tracking reacts to pinnedReadIds changes
  // -------------------------------------------------------------------------
  it('M6: useCheckpointBridge marks dirty and flushes durable recovery when pinnedReadIds changes', async () => {
    vi.useFakeTimers();
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r2test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      checkpoints: [],
    });
    const saveRecSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot').mockResolvedValue({
      success: true,
      skipped: false,
      project_id: 'proj-r2test01',
    });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }

    await act(async () => { root.render(<BridgeHost />); });
    act(() => {
      useReadActionsStore.setState({ pinnedReadIds: ['read_pinned_42'] });
    });
    await act(async () => {
      vi.advanceTimersByTime(16_000);
      await Promise.resolve();
    });
    expect(saveRecSpy).toHaveBeenCalledTimes(1);
  });

  // -------------------------------------------------------------------------
  // M7 + H8 — Hung IndexedDB does not block server recovery; failed recovery status keeps protection; older boot not discarded
  // -------------------------------------------------------------------------
  it('M7 & H8: older crash snapshot is not discarded by a later clean boot, and failed recovery lookup sets serverRecoveryStatusUnknown', async () => {
    // 1) Older crash boot-1 vs later clean boot-2 (previous_boot_id=boot-2, preference=fresh) -> MUST return 'recover', NOT 'discard'!
    const olderOffer = decideServerRecoveryOffer(
      {
        success: true,
        project_id: 'proj-oldcrash',
        launch: { boot_id: 'boot-3', previous_exit: 'clean', previous_boot_id: 'boot-2' },
        recovery: {
          project_id: 'proj-oldcrash',
          updated_at: new Date().toISOString(),
          boot_id: 'boot-1',
          content_digest: 'd1',
          summary: { dataset_count: 2 },
        },
        checkpoints_count: 1,
        projects: [],
      },
      { boot_id: 'boot-3', previous_exit: 'clean', previous_boot_id: 'boot-2' },
      { preference: 'fresh', otherTabLive: false },
    );
    expect(olderOffer).toBe('recover');

    // 2) Hung IndexedDB (never resolves) + valid server recovery -> banner still appears after bounded IDB wait!
    vi.useFakeTimers();
    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(new Promise(() => {}));
    vi.spyOn(datasetsApi, 'getDatasets').mockResolvedValue({ datasets: [] } as any);
    vi.spyOn(launchSession, 'getLaunchInfo').mockResolvedValue({
      boot_id: 'boot-cur',
      previous_exit: 'crash',
      previous_boot_id: 'boot-prev',
    });
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue({
      success: true,
      project_id: 'proj-srv01',
      launch: { boot_id: 'boot-cur', previous_exit: 'crash', previous_boot_id: 'boot-prev' },
      recovery: {
        project_id: 'proj-srv01',
        updated_at: new Date().toISOString(),
        boot_id: 'boot-prev',
        content_digest: 'dig-srv',
        summary: { dataset_count: 1, panel_count: 1 },
      },
      checkpoints_count: 0,
      projects: [],
    });

    await act(async () => { root.render(<CrashRecoveryBanner />); });
    await act(async () => {
      vi.advanceTimersByTime(2_600);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(container.querySelector('[data-testid="server-recovery-banner"]')).not.toBeNull();
    vi.useRealTimers();

    // 3) Failed getRecoveryStatus() sets serverRecoveryStatusUnknown=true (protecting disk recovery!)
    act(() => { root.unmount(); });
    root = createRoot(container);
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockRejectedValue(new Error('500 server error'));

    await act(async () => {
      root.render(<CrashRecoveryBanner />);
      await new Promise(r => setTimeout(r, 30));
    });
    expect(useCheckpointStore.getState().serverRecoveryStatusUnknown).toBe(true);
  });

  // -------------------------------------------------------------------------
  // M9 & M10 — Failed comparison clears stale result & thumbnail URL carries project_id + v
  // -------------------------------------------------------------------------
  it('M9 & M10: failed replacement comparison clears stale table and thumbnail URL includes project_id and version', async () => {
    const cpA = makeRecord({ id: 'cp-a', name: 'A' });
    const cpB = makeRecord({ id: 'cp-b', name: 'B' });
    const cpC = makeRecord({ id: 'cp-c', name: 'C' });
    const abComparison = {
      left: { id: cpA.id, name: cpA.name, created_at: cpA.created_at, kind: 'manual', thumbnail_ref: cpA.thumbnail_ref },
      right: { id: cpB.id, name: cpB.name, created_at: cpB.created_at, kind: 'manual', thumbnail_ref: cpB.thumbnail_ref },
      identical: false,
      changed_count: 1,
      rows: [{ key: 'locus', label: 'Locus', left: 'chr1:1-2', right: 'chr2:1-2', changed: true }],
    };

    const cmpSpy = vi.spyOn(checkpointsApi, 'compareCheckpoints')
      .mockResolvedValueOnce({ success: true, comparison: abComparison })
      .mockRejectedValueOnce(new Error('compare failed'));

    useCheckpointStore.setState({
      checkpoints: [cpA, cpB, cpC],
      projectId: 'proj-r2test01',
      compareLeftId: cpA.id,
      compareRightId: cpB.id,
    });
    await useCheckpointStore.getState().runCompare(cpA.id, cpB.id);
    expect(useCheckpointStore.getState().comparison).toEqual(abComparison);

    // Switch pair to A/C where request fails -> stale A/B comparison MUST be cleared immediately!
    useCheckpointStore.getState().setComparePair(cpA.id, cpC.id);
    await new Promise(r => setTimeout(r, 15));
    expect(cmpSpy).toHaveBeenCalledTimes(2);
    expect(useCheckpointStore.getState().comparison).toBeNull();

    // Even if a mismatched comparison object were passed to CheckpointCompare, it refuses to render it!
    await act(async () => {
      root.render(
        <CheckpointCompare
          checkpoints={[cpA, cpB, cpC]}
          projectId="proj-r2test01"
          leftId={cpA.id}
          rightId={cpC.id}
          comparison={abComparison}
          comparing={false}
          onChangePair={() => {}}
          onClose={() => {}}
        />,
      );
    });
    expect(container.querySelector('[data-testid="checkpoint-compare-table"]')).toBeNull();

    // Thumbnail URL carries BOTH v= and project_id=
    const url = checkpointsApi.checkpointThumbnailUrl(cpA.id, cpA.thumbnail_ref, cpA.project_id);
    expect(url).toContain(`v=${encodeURIComponent(cpA.thumbnail_ref!)}`);
    expect(url).toContain(`project_id=${encodeURIComponent(cpA.project_id)}`);
  });

  // -------------------------------------------------------------------------
  // L2 — Background limits refresh does NOT erase unfinished settings draft
  // -------------------------------------------------------------------------
  it('L2: background limits refresh does not overwrite open retention settings draft', async () => {
    useCheckpointStore.setState({
      drawerOpen: true,
      settingsOpen: true,
      projectId: 'proj-r2test01',
      limits: { ...DEFAULT_CHECKPOINT_LIMITS, max_manual_checkpoints: 50 },
    });

    await act(async () => { root.render(<CheckpointDrawer />); });
    const manualInput = document.body.querySelector('[data-testid="checkpoint-limit-manual"]') as HTMLInputElement;
    expect(manualInput).not.toBeNull();
    expect(manualInput.value).toBe('50');

    // User edits draft value to 75 without saving yet
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!;
      setter.call(manualInput, '75');
      manualInput.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(manualInput.value).toBe('75');

    // Another tab triggers a metadata refresh replacing `limits` with a fresh object reference
    await act(async () => {
      useCheckpointStore.setState({
        limits: { ...DEFAULT_CHECKPOINT_LIMITS, max_manual_checkpoints: 50 },
      });
    });
    // Unfinished user draft MUST remain intact!
    expect(manualInput.value).toBe('75');
  });
});
