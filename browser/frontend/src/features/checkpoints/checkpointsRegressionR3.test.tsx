/**
 * Automated regression suite covering ALL frontend findings from Review R3 audit:
 * N2, H4, H5, H6, H7, H8, H9, M6, M7, M9.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  canSkipCheckpointAutoBackup,
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import { useWorkspaceStore, setWorkspace, setPlotsTab } from '../plots/workspace';
import { CheckpointDrawer } from './CheckpointDrawer';
import { CheckpointCompare } from './CheckpointCompare';
import {
  adoptInitialWorkspaceGeneration,
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  observeWorkspaceGeneration,
  onWorkspaceGenerationAdvance,
  resetWorkspaceGenerationForTests,
} from './workspaceGeneration';
import {
  resetHydrationCoordinatorForTests,
  runCoordinatedWork,
} from './hydrationCoordinator';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import {
  decideLaunchOffer,
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
} from '../../utils/launchSession';
import { fetchApiResponse } from '../../api/sharedFetch';
import * as checkpointsApi from '../../api/checkpoints';
import * as historyStorage from '../../stores/historyStorage';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import type { CheckpointRecord } from '../../api/checkpoints';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<CheckpointRecord> = {}): CheckpointRecord {
  return {
    id: 'cp-r3test01',
    project_id: 'proj-r3test01',
    name: 'Baseline',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: null,
    content_digest: 'a'.repeat(64),
    summary: { dataset_count: 1, panel_count: 1 },
    logical_bytes: 1024,
    stored_bytes: 512,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 Review R3 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root | null = null;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    localStorage.clear();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    resetLaunchInfoForTests();
    resetLaunchOfferForTests();
    delete (window as unknown as { __FIBERBROWSER_LAB__?: unknown }).__FIBERBROWSER_LAB__;
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: false,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r3test01',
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
    });
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', paths: ['/tmp/demo.bam'], data_type: 'bam', color: '#2563eb' } as never],
      panels: [{ id: 'p1', datasetId: 'ds1', stateKey: 'ds1', contentType: 'dataset', collapsed: false } as never],
      chrom: 'chr19',
      start: 47514000,
      end: 47518000,
      activeReadIds: {},
      readTrackStatus: {},
      publicMode: false,
    } as never);
    useWorkspaceStore.setState({ view: 'browser', plotsTab: 'plot' });
  });

  afterEach(() => {
    if (root) {
      act(() => root!.unmount());
      root = null;
    }
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    delete (window as unknown as { __FIBERBROWSER_LAB__?: unknown }).__FIBERBROWSER_LAB__;
  });

  // -------------------------------------------------------------------------
  // M7: IndexedDB decideLaunchOffer checks previous_boot_id consistently
  // -------------------------------------------------------------------------
  it('M7: decideLaunchOffer refuses to discard or downgrade crash snapshot from boot-1 after unrelated clean boot-2', () => {
    const entryFromBoot1 = {
      state: {
        datasets: [{ id: 'ds1', label: 'A', paths: ['/a.bam'], color: '#000', data_type: 'bam' as const }],
        chrom: 'chr19',
        start: 1000,
        end: 2000,
        selectedPeaks: [1],
      } as never,
      timestamp: Date.now() - 120_000,
      acted: true,
      bootId: 'boot-1',
    };
    const launchAfterCleanBoot2 = {
      boot_id: 'boot-3',
      previous_boot_id: 'boot-2',
      previous_exit: 'clean' as const,
    };
    // Even with remembered preference='fresh', boot-1 snapshot MUST offer 'recover', NEVER 'discard'!
    expect(
      decideLaunchOffer(entryFromBoot1, launchAfterCleanBoot2, {
        hasWork: () => true,
        preference: 'fresh',
      }),
    ).toBe('recover');
    // With preference='reopen', NEVER 'auto-reopen' (asks interactively via 'reopen')!
    expect(
      decideLaunchOffer(entryFromBoot1, launchAfterCleanBoot2, {
        hasWork: () => true,
        preference: 'reopen',
      }),
    ).toBe('reopen');
    // And with preference='ask', asks interactively ('reopen', preserving launchSession.update contract)
    expect(
      decideLaunchOffer(entryFromBoot1, launchAfterCleanBoot2, {
        hasWork: () => true,
        preference: 'ask',
      }),
    ).toBe('reopen');
  });

  // -------------------------------------------------------------------------
  // N2 + M7: Hung IndexedDB never blocks server recovery, and late IDB still resolves
  // -------------------------------------------------------------------------
  it('N2+M7: hung IndexedDB never blocks server recovery banner from appearing immediately', async () => {
    useBrowserStore.setState({ datasets: [], panels: [] } as never);
    // IndexedDB never resolves; /api/session/launch never resolves; ONLY /api/checkpoints/recovery resolves!
    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(new Promise(() => {}));
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/checkpoints/recovery')) {
        return new Response(JSON.stringify({
          success: true,
          project_id: 'proj-r3srv01',
          launch: { boot_id: 'boot-now', previous_boot_id: 'boot-prev', previous_exit: 'crash' },
          recovery: {
            project_id: 'proj-r3srv01',
            updated_at: new Date().toISOString(),
            boot_id: 'boot-prev',
            state_ref: 'a'.repeat(64),
            content_digest: 'b'.repeat(64),
            summary: { dataset_count: 1, panel_count: 1, has_work: true },
          },
          checkpoints_count: 1,
          projects: [],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/datasets')) {
        return new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/session/launch')) {
        return new Promise<Response>(() => {});
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    }));

    root = createRoot(container);
    await act(async () => {
      root!.render(<CrashRecoveryBanner />);
      for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 10));
    });

    // Server recovery banner appeared immediately WITHOUT waiting on hung IndexedDB or hung /api/session/launch!
    const banner = container.querySelector('[data-testid="server-recovery-banner"]');
    expect(banner).not.toBeNull();
    expect(useCheckpointStore.getState().serverRecoveryOfferActive).toBe(true);
  });

  // -------------------------------------------------------------------------
  // H5: Startup datasets gen 1 + status gen 2 adopts gen 1 and observes gen 2
  // -------------------------------------------------------------------------
  it('H5: startup mismatch between datasets gen 1 and status gen 2 triggers reconciliation instead of suppressing hydration', () => {
    const advances: number[] = [];
    const unsub = onWorkspaceGenerationAdvance(g => advances.push(g));
    try {
      const datasetsGen = 1;
      const statusGen = 2;
      adoptInitialWorkspaceGeneration(Math.min(datasetsGen, statusGen));
      observeWorkspaceGeneration(Math.max(datasetsGen, statusGen));
      expect(getWorkspaceGeneration()).toBe(1);
      expect(getObservedWorkspaceGeneration()).toBe(2);
      expect(advances).toEqual([2]);
    } finally {
      unsub();
    }
  });

  // -------------------------------------------------------------------------
  // H6: Exact target generation matching, stale restore refusal, session_import mode preservation
  // -------------------------------------------------------------------------
  it('H6: gen-2 request rejects gen-3 payload as stale, stale restore returns success:false, and session_import preserves its callback', async () => {
    // 6a) Gen-2 request receiving gen-3 payload -> skippedStale: true, never returns gen-3 verification!
    const applyGen2 = vi.fn(async () => ({ result: { gen: 3 }, verification: { verified: true } }));
    const out2 = await runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 3 }),
      applyGen2,
      { verified: false },
    );
    expect(out2.skippedStale).toBe(true);
    expect(out2.supersededByGeneration).toBe(3);
    expect(out2.verification.verified).toBe(false);
    expect(applyGen2).not.toHaveBeenCalled();

    // 6b) Stale restoreCheckpoint returns { success: false, stale: true } and NEVER posts restore_ack!
    resetHydrationCoordinatorForTests();
    resetWorkspaceGenerationForTests();
    observeWorkspaceGeneration(10);
    const ackCalls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/restore_ack')) {
        ackCalls.push(url);
        return new Response(JSON.stringify({ success: true }), { status: 200 });
      }
      if (url.includes('/restore')) {
        return new Response(JSON.stringify({
          success: true,
          workspace_generation: 5,
          op_id: 'op-stale-5',
          checkpoint: makeRecord({ id: 'cp-stale5' }),
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    }));
    const restoreRes = await checkpointsApi.restoreCheckpoint('cp-stale5', { verifyDisplayedReads: false });
    expect(restoreRes.success).toBe(false);
    expect(restoreRes.stale).toBe(true);
    expect(ackCalls).toHaveLength(0);

    // 6c) Ordinary session_import arriving concurrently with checkpoint hydration for same gen STILL runs its own callback!
    resetHydrationCoordinatorForTests();
    resetWorkspaceGenerationForTests();
    let releaseCkpt!: () => void;
    const ckptGate = new Promise<void>(r => { releaseCkpt = r; });
    const ckptApply = vi.fn(async () => {
      await ckptGate;
      return { result: { kind: 'checkpoint' }, verification: { verified: true } };
    });
    const importApply = vi.fn(async () => ({
      result: { kind: 'session_import', historyRestored: true },
      verification: { verified: true },
    }));

    const pCkpt = runCoordinatedWork(7, async () => ({ workspace_generation: 7 }), ckptApply, { verified: false }, { mode: 'checkpoint' });
    const pImport = runCoordinatedWork(7, async () => ({ workspace_generation: 7 }), importApply, { verified: false }, { mode: 'session_import' });
    releaseCkpt();
    const [rCkpt, rImport] = await Promise.all([pCkpt, pImport]);
    expect(ckptApply).toHaveBeenCalledTimes(1);
    expect(importApply).toHaveBeenCalledTimes(1);
    expect(rCkpt.result).toEqual({ kind: 'checkpoint' });
    expect(rImport.result).toEqual({ kind: 'session_import', historyRestored: true });
  });

  // -------------------------------------------------------------------------
  // H7: fetchApiResponse injects X-FiberBrowser-Lab-User on every lab polling/hydration request
  // -------------------------------------------------------------------------
  it('H7: lab page automatically attaches X-FiberBrowser-Lab-User to heartbeat, jupyter, hydration, and datasets calls', async () => {
    (window as unknown as { __FIBERBROWSER_LAB__?: unknown }).__FIBERBROWSER_LAB__ = {
      user: 'alice',
      role: 'member',
      auth: 'accounts',
      anonymous: false,
      jobs: true,
    };
    const seenHeaders: Record<string, string | null> = {};
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const h = new Headers(init?.headers);
      seenHeaders[url] = h.get('X-FiberBrowser-Lab-User');
      return new Response(JSON.stringify({ ok: true, datasets: [] }), { status: 200 });
    }));

    await fetchApiResponse('/api/tabs/heartbeat?tab=t1', { method: 'POST' });
    await fetchApiResponse('/api/jupyter/state', { method: 'GET' });
    await fetchApiResponse('/api/workspace/hydration', { method: 'GET' });
    await fetchApiResponse('/api/datasets', { method: 'GET' });

    expect(seenHeaders['/api/tabs/heartbeat?tab=t1']).toBe('alice');
    expect(seenHeaders['/api/jupyter/state']).toBe('alice');
    expect(seenHeaders['/api/workspace/hydration']).toBe('alice');
    expect(seenHeaders['/api/datasets']).toBe('alice');
  });

  // -------------------------------------------------------------------------
  // H4: saveManual binds expectedProjectId from active checkpointStore.projectId
  // -------------------------------------------------------------------------
  it('H4: saveManual passes expectedProjectId to createCheckpoint', async () => {
    useCheckpointStore.setState({ projectId: 'proj-r3origin' });
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      checkpoint: makeRecord({ id: 'cp-manual1', project_id: 'proj-r3origin', name: 'Manual' }),
      deduplicated: false,
      workspace_generation: 2,
      checkpoint_revision: 1,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r3origin',
      active_checkpoint_id: 'cp-manual1',
      workspace_generation: 2,
      checkpoint_revision: 1,
      physical_bytes: 512,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 1,
      auto_count: 0,
      recovery: null,
      checkpoints: [makeRecord({ id: 'cp-manual1', project_id: 'proj-r3origin', name: 'Manual' })],
    });

    await useCheckpointStore.getState().saveManual('Manual');
    expect(createSpy).toHaveBeenCalledTimes(1);
    expect(createSpy.mock.calls[0][1]?.expectedProjectId).toBe('proj-r3origin');
  });

  // -------------------------------------------------------------------------
  // H8: Incomplete recovery verification preserves expectedDigest & expectedUpdatedAt on retry
  // -------------------------------------------------------------------------
  it('H8: recovery verification warning preserves expectedDigest and expectedUpdatedAt across retry clicks', async () => {
    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: true,
      checkpointId: 'cp-auto-r3h8',
    });
    const restoreRecSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot').mockResolvedValue({
      success: true,
      project_id: 'proj-r3rec01',
      workspace_generation: 4,
      verification: { verified: false, timedOut: true, panels: {} },
      payload: { workspace_generation: 4 },
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r3rec01',
      active_checkpoint_id: null,
      workspace_generation: 4,
      checkpoint_revision: 1,
      physical_bytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 0,
      auto_count: 0,
      recovery: null,
      checkpoints: [],
    });

    await useCheckpointStore.getState().restoreRecoveryByProject('proj-r3rec01', {
      expectedDigest: 'c'.repeat(64),
      expectedUpdatedAt: '2026-12-22T05:00:00+00:00',
    });

    const warning = useCheckpointStore.getState().lastVerificationWarning;
    expect(warning?.expectedDigest).toBe('c'.repeat(64));
    expect(warning?.expectedUpdatedAt).toBe('2026-12-22T05:00:00+00:00');

    // Render drawer closed -> click toast Retry button -> MUST take safety backup AND pass expectedDigest & expectedUpdatedAt!
    root = createRoot(container);
    await act(async () => {
      root!.render(<CheckpointDrawer />);
    });
    const retryToastBtn = document.querySelector('[data-testid="checkpoint-verification-retry-toast"]') as HTMLButtonElement | null;
    expect(retryToastBtn).not.toBeNull();
    restoreRecSpy.mockClear();
    saveAutoSpy.mockClear();
    await act(async () => {
      retryToastBtn!.click();
      await new Promise(r => setTimeout(r, 10));
    });
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    expect(restoreRecSpy).toHaveBeenCalledTimes(1);
    expect(restoreRecSpy.mock.calls[0][0]).toMatchObject({
      projectId: 'proj-r3rec01',
      expectedDigest: 'c'.repeat(64),
      expectedUpdatedAt: '2026-12-22T05:00:00+00:00',
    });
  });

  // -------------------------------------------------------------------------
  // H9: openProjectById preserves verificationFailed & centralized backup eligibility blocks bypass
  // -------------------------------------------------------------------------
  it('H9: openProjectById preserves verificationFailed and restoreById refuses skipAutoBackup when unverified', async () => {
    const warn = {
      checkpointId: 'cp-unver',
      checkpointName: 'Unverified',
      message: 'Verification incomplete',
      verification: { verified: false, timedOut: false, panels: {} },
    };
    useCheckpointStore.setState({
      projectId: 'proj-old',
      verificationFailed: true,
      dirtySinceCheckpoint: false,
      lastVerificationWarning: warn,
      checkpoints: [makeRecord({ id: 'cp-target', project_id: 'proj-new' })],
    });

    vi.spyOn(checkpointsApi, 'openCheckpointProject').mockResolvedValue({
      success: true,
      project_id: 'proj-new',
      active_checkpoint_id: null,
      workspace_generation: 2,
      checkpoint_revision: 3,
      physical_bytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 1,
      auto_count: 0,
      recovery: null,
      checkpoints: [makeRecord({ id: 'cp-target', project_id: 'proj-new' })],
    });

    await useCheckpointStore.getState().openProjectById('proj-new');
    // Metadata-only project switch MUST preserve verificationFailed & lastVerificationWarning!
    expect(useCheckpointStore.getState().verificationFailed).toBe(true);
    expect(useCheckpointStore.getState().lastVerificationWarning).toEqual(warn);
    expect(canSkipCheckpointAutoBackup(useCheckpointStore.getState())).toBe(false);

    // Even if a caller passes skipAutoBackup: true, restoreById MUST still run saveAutomatic!
    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: false,
      checkpointId: null,
    });
    const ok = await useCheckpointStore.getState().restoreById('cp-target', { skipAutoBackup: true });
    expect(ok).toBe(false);
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
  });

  // -------------------------------------------------------------------------
  // M6: Persisted workspace view & plotsTab changes mark workspace dirty in useCheckpointBridge
  // -------------------------------------------------------------------------
  it('M6: changing workspace view or plotsTab marks checkpoint store dirty', async () => {
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r3m6',
      active_checkpoint_id: 'cp-1',
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 1,
      auto_count: 0,
      recovery: null,
      checkpoints: [makeRecord({ id: 'cp-1', project_id: 'proj-r3m6' })],
    });
    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    root = createRoot(container);
    await act(async () => {
      root!.render(<BridgeHost />);
      await new Promise(r => setTimeout(r, 10));
    });
    useCheckpointStore.setState({ dirtySinceCheckpoint: false, changeCountSinceCheckpoint: 0 });

    act(() => { setWorkspace('plots'); });
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);

    useCheckpointStore.setState({ dirtySinceCheckpoint: false, changeCountSinceCheckpoint: 0 });
    act(() => { setPlotsTab('gallery'); });
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
  });

  // -------------------------------------------------------------------------
  // M9: Peer-driven refresh() switching projects invalidates stale comparisons even with coinciding IDs
  // -------------------------------------------------------------------------
  it('M9: peer-driven project switch in refresh() clears comparison and CheckpointCompare rejects mismatched project', async () => {
    const compFromA = {
      left: { id: 'cp-same-1', name: 'A1', created_at: new Date().toISOString(), kind: 'manual' as const, thumbnail_ref: null },
      right: { id: 'cp-same-2', name: 'A2', created_at: new Date().toISOString(), kind: 'manual' as const, thumbnail_ref: null },
      identical: false,
      equality_verified: true,
      changed_count: 1,
      rows: [{ key: 'locus', label: 'Locus', left: 'chr1:1-10', right: 'chr2:1-10', changed: true }],
    };
    useCheckpointStore.setState({
      projectId: 'proj-A',
      compareOpen: true,
      compareLeftId: 'cp-same-1',
      compareRightId: 'cp-same-2',
      comparison: compFromA,
      comparisonProjectId: 'proj-A',
    });

    // Peer window switched workspace to proj-B which happens to have identical checkpoint IDs!
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-B',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 5,
      physical_bytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 2,
      auto_count: 0,
      recovery: null,
      checkpoints: [
        makeRecord({ id: 'cp-same-1', project_id: 'proj-B', name: 'B1' }),
        makeRecord({ id: 'cp-same-2', project_id: 'proj-B', name: 'B2' }),
      ],
    });

    await useCheckpointStore.getState().refresh();
    const st = useCheckpointStore.getState();
    expect(st.projectId).toBe('proj-B');
    expect(st.comparison).toBeNull();
    expect(st.comparisonProjectId).toBeNull();
    expect(st.compareLeftId).toBeNull();
    expect(st.compareRightId).toBeNull();

    // Even if CheckpointCompare receives stale comparisonProjectId='proj-A' while projectId='proj-B', it refuses to render!
    root = createRoot(container);
    await act(async () => {
      root!.render(
        <CheckpointCompare
          checkpoints={st.checkpoints}
          projectId="proj-B"
          leftId="cp-same-1"
          rightId="cp-same-2"
          comparison={compFromA}
          comparisonProjectId="proj-A"
          comparing={false}
          onChangePair={() => {}}
          onClose={() => {}}
        />,
      );
    });
    expect(container.textContent).not.toContain('chr1:1-10');
  });
});
