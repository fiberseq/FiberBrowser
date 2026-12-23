/**
 * Automated regression suite covering ALL frontend findings from Round 7 audit:
 * H03 (cold SessionRestoreHost propagates BOTH X-FiberBrowser-Project-Id AND X-FiberBrowser-Workspace-Generation),
 * H05 (local edits during restore refresh preserved; stale manual save never clobbers newer project/dirty/verification),
 * H06 (recovery hydration with active_checkpoint_id=T preserves restore_source recovery retry receipt),
 * H11 (bridge capture NACKs when browser workspace generation is uninitialized/mismatched),
 * M07 (delayed same-project gen-1 recovery response never overwrites gen-2 recovery metadata or CAS digest),
 * M08 (joined hydration never leaves checkpointStore.busy permanently stuck as 'restoring'),
 * M09 (cold launch null -> 1 generation adoption does NOT cancel automatic reopen),
 * M12 (recovery-status retry never permanently stops after 3 failures; focus/capped backoff reconciles),
 * M13 (late recovery-supplied launch info registers tab presence heartbeat even when /api/session/launch failed).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import {
  observePendingCheckpointOp,
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import {
  resetHydrationCoordinatorForTests,
  runCoordinatedWork,
} from './hydrationCoordinator';
import { closeCheckpointSyncChannelForTests } from './windowSync';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import { SessionRestoreHost } from '../../components/controls/sidebar/file/SessionRestoreHost';
import {
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
  setLastSessionPreference,
  useLaunchUiStore,
} from '../../utils/launchSession';
import { requestSessionRestore } from '../../utils/sessionRestore';
import * as checkpointsApi from '../../api/checkpoints';
import * as historyStorage from '../../stores/historyStorage';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import { stopTabHeartbeat } from '../../utils/tabPresence';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeServerRecoveryStatus(projectId = 'proj-r7srv01', withRecovery = true) {
  return {
    success: true,
    project_id: projectId,
    launch: {
      boot_id: 'boot-r7-cur',
      previous_exit: 'clean',
      previous_boot_id: 'boot-r7-prev',
    },
    recovery: withRecovery
      ? {
          project_id: projectId,
          updated_at: new Date().toISOString(),
          boot_id: 'boot-r7-prev',
          content_digest: 'digest-r7-prev',
          summary: { dataset_count: 1, panel_count: 1 },
        }
      : null,
    checkpoints_count: 1,
    projects: [],
  };
}

describe('Checkpoints Phase 2 Round 7 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root | null = null;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    localStorage.clear();
    stopTabHeartbeat();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    closeCheckpointSyncChannelForTests();
    resetLaunchInfoForTests();
    resetLaunchOfferForTests();
    useLaunchUiStore.setState({ deciding: false, offerShown: false, lastSession: null, restoring: false });
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: false,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r7test01',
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
      datasets: [],
      panels: [],
      orthogonalTracks: [],
      annotationFiles: [],
      modificationOverlays: [],
      genes: [],
      fastaPath: null,
      currentGenome: null,
      hasFasta: false,
      selectedFeatures: [],
      featureHub: { scans: [], ui: {}, anchors: [], selected: [], assocRuns: [] },
      chrom: 'chr19',
      start: 47514000,
      end: 47518000,
      activeReadIds: {},
      readTrackStatus: {},
      clusterAssignments: {},
      selectedPeaks: new Set(),
      footprintGroups: [],
      catalog: [],
      savedTracks: [],
      captureRegions: [],
      compositeTracks: [],
      publicMode: false,
      _historyStack: [],
      _historyIndex: -1,
    } as never);
  });

  afterEach(() => {
    stopTabHeartbeat();
    vi.useRealTimers();
    if (root) {
      act(() => root!.unmount());
      root = null;
    }
    container.remove();
    closeCheckpointSyncChannelForTests();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  // -------------------------------------------------------------------------
  // H03: Cold SessionRestoreHost (null appliedGeneration) propagates BOTH project_id AND generation!
  // -------------------------------------------------------------------------
  it('H03: cold SessionRestoreHost binds BOTH X-FiberBrowser-Project-Id and X-FiberBrowser-Workspace-Generation from backup', async () => {
    // Applied generation intentionally stays NULL (cold start)!
    useBrowserStore.setState({ fastaPath: '/data/ref.fa', hasFasta: true } as never);
    useCheckpointStore.setState({ projectId: null, autoPromptHostMounted: true });

    vi.spyOn(checkpointsApi, 'listCheckpoints').mockImplementation(() => new Promise(() => {}));
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 1,
      checkpoint_revision: 1,
      checkpoint: {
        id: 'cp-cold-h03',
        project_id: 'proj-cold-h03',
        name: 'Before replacing session',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        kind: 'automatic',
        summary: {},
        logical_bytes: 100,
        stored_bytes: 50,
        pinned: false,
      },
    });

    const importHeaders: Record<string, string>[] = [];
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/session/check_files')) {
        return Promise.resolve(new Response(JSON.stringify({ files: [], missing: 0, changed: 0 }), { status: 200 }));
      }
      if (url.includes('/api/session/import')) {
        const hdrs: Record<string, string> = {};
        if (init?.headers && typeof init.headers === 'object') {
          for (const [k, v] of Object.entries(init.headers as Record<string, string>)) {
            hdrs[k] = String(v);
          }
        }
        importHeaders.push(hdrs);
        return Promise.resolve(new Response(JSON.stringify({
          success: true,
          workspace_generation: 2,
          viewport: { chrom: 'chr19', start: 1, end: 100 },
          datasets: [],
          results: {},
        }), { status: 200 }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));

    await act(async () => {
      root = createRoot(container);
      root.render(<SessionRestoreHost />);
    });

    await requestSessionRestore({
      version: '2.0',
      viewport: { chrom: 'chr19', start: 1, end: 100 },
      datasets: [],
    });

    expect(importHeaders.length).toBe(1);
    expect(importHeaders[0]['X-FiberBrowser-Project-Id']).toBe('proj-cold-h03');
    expect(importHeaders[0]['X-FiberBrowser-Workspace-Generation']).toBe('1');
  });

  // -------------------------------------------------------------------------
  // H05: Edits during restore refresh are preserved; stale manual save never clobbers replacement B
  // -------------------------------------------------------------------------
  it('H05: local edits during restore refresh are preserved, and stale saveManual never clobbers project B', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    useCheckpointStore.setState({ projectId: 'proj-A' });

    // Part A: Restore completes, user edits DURING refresh() -> dirtySinceCheckpoint MUST stay true!
    vi.spyOn(checkpointsApi, 'restoreCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      verification: { verified: true, panels: {}, timedOut: false },
      checkpoint: {
        id: 'cp-a1',
        project_id: 'proj-A',
        name: 'A1',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        kind: 'manual',
        summary: {},
        logical_bytes: 10,
        stored_bytes: 10,
        pinned: false,
      },
    } as never);

    let resolveRestoreRefresh!: () => void;
    const refreshSpy = vi.spyOn(useCheckpointStore.getState(), 'refresh').mockImplementation(
      () => new Promise<void>(r => { resolveRestoreRefresh = r; }),
    );

    const pendingRestore = useCheckpointStore.getState().restoreById('cp-a1', { skipAutoBackup: true });
    await vi.waitFor(() => expect(typeof resolveRestoreRefresh).toBe('function'));
    // User makes a local edit AFTER hydration finished while refresh is still pending!
    useCheckpointStore.getState().noteLocalChange();
    resolveRestoreRefresh();
    await pendingRestore;
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().changeCountSinceCheckpoint).toBeGreaterThanOrEqual(1);

    // Part B: Manual save in A delays refresh while workspace replaces into project B with dirty + verificationFailed!
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      checkpoint_revision: 2,
      checkpoint: {
        id: 'cp-manual-A',
        project_id: 'proj-A',
        name: 'Manual A',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        kind: 'manual',
        summary: {},
        logical_bytes: 10,
        stored_bytes: 10,
        pinned: false,
      },
    });
    let resolveSaveRefresh!: () => void;
    refreshSpy.mockImplementation(() => new Promise<void>(r => { resolveSaveRefresh = r; }));

    const pendingSave = useCheckpointStore.getState().saveManual('Manual A');
    await vi.waitFor(() => expect(typeof resolveSaveRefresh).toBe('function'));

    observeWorkspaceGeneration(3);
    setWorkspaceGeneration(3);
    useCheckpointStore.setState({
      projectId: 'proj-B',
      activeCheckpointId: 'cp-B',
      dirtySinceCheckpoint: true,
      verificationFailed: true,
    });

    resolveSaveRefresh();
    const out = await pendingSave;
    expect(out).toBeNull();
    expect(useCheckpointStore.getState().activeCheckpointId).toBe('cp-B');
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().verificationFailed).toBe(true);
    expect(useCheckpointStore.getState().busy).toBeNull();
  });

  // -------------------------------------------------------------------------
  // H06: Recovery hydration with active_checkpoint_id=T preserves recovery retry receipt
  // -------------------------------------------------------------------------
  it('H06: hydration of recovery snapshot with active_checkpoint_id=T keeps isRecovery & digest for retry', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 2 }), { status: 200 }))));
    vi.spyOn(checkpointsApi, 'getWorkspaceHydration').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      project_id: 'proj-r7test01',
      active_checkpoint_id: 'cp-T',
      recovered: true,
      restore_source: {
        kind: 'recovery',
        project_id: 'proj-r7test01',
        content_digest: 'dig-rec-999',
        updated_at: '2026-12-22T05:00:00Z',
      },
      checkpoint: {
        id: null,
        kind: 'recovery',
        name: 'Recovered session',
        content_digest: 'dig-rec-999',
        updated_at: '2026-12-22T05:00:00Z',
      },
      viewport: { chrom: 'chr19', start: 1, end: 100 },
      datasets: [],
      panel_read_scopes: {},
    } as never);
    vi.spyOn(checkpointsApi, 'acknowledgeBrowserRestore').mockResolvedValue({ accepted: true });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r7test01',
      active_checkpoint_id: 'cp-T',
      workspace_generation: 2,
      checkpoint_revision: 2,
      physical_bytes: 0,
      checkpoints: [],
    });

    const noteSpy = vi.spyOn(useCheckpointStore.getState(), 'noteRestored');
    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    await act(async () => {
      root = createRoot(container);
      root.render(<BridgeHost />);
      await Promise.resolve();
    });

    // Trigger real bridge hydration of gen 2 (with active_checkpoint_id='cp-T' AND restore_source.kind='recovery')!
    await act(async () => {
      observeWorkspaceGeneration(2);
      await new Promise(r => setTimeout(r, 40));
    });
    expect(noteSpy).toHaveBeenCalledWith(
      'cp-T',
      expect.objectContaining({
        isRecovery: true,
        expectedDigest: 'dig-rec-999',
        expectedUpdatedAt: '2026-12-22T05:00:00Z',
      }),
    );

    // And when verification fails on that recovery payload, lastVerificationWarning keeps isRecovery + digest!
    useCheckpointStore.getState().noteRestored('cp-T', {
      isRecovery: true,
      checkpointName: 'Recovered workspace',
      projectId: 'proj-r7test01',
      workspaceGeneration: 2,
      expectedDigest: 'dig-rec-999',
      expectedUpdatedAt: '2026-12-22T05:00:00Z',
      verification: { verified: false, panels: { demo: { matched: false } as never }, timedOut: false },
    });

    const warn = useCheckpointStore.getState().lastVerificationWarning;
    expect(warn?.isRecovery).toBe(true);
    expect(warn?.expectedDigest).toBe('dig-rec-999');
    expect(warn?.expectedUpdatedAt).toBe('2026-12-22T05:00:00Z');
  });

  // -------------------------------------------------------------------------
  // H11: Bridge capture NACKs when applied generation is uninitialized (null) instead of sending null
  // -------------------------------------------------------------------------
  it('H11: bridge capture NACKs with error when workspace generation is uninitialized', async () => {
    const ackPayloads: Array<Record<string, unknown>> = [];
    vi.spyOn(checkpointsApi, 'acknowledgeBrowserCapture').mockImplementation(async (p) => {
      ackPayloads.push(p as unknown as Record<string, unknown>);
      return { accepted: true };
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r7test01',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 0,
      physical_bytes: 0,
      checkpoints: [],
    });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    await act(async () => {
      root = createRoot(container);
      root.render(<BridgeHost />);
      await Promise.resolve();
    });

    // Applied generation is still null; trigger capture op for gen 1 -> MUST send error ACK, NOT workspace_generation: null!
    await act(async () => {
      observePendingCheckpointOp({ op_id: 'op-cap-null', type: 'capture', workspace_generation: 1 });
      await new Promise(r => setTimeout(r, 30));
    });
    expect(ackPayloads.length).toBe(1);
    expect(ackPayloads[0].error).toBeTruthy();
    expect(ackPayloads[0].frontend_state).toBeUndefined();
  });

  // -------------------------------------------------------------------------
  // M07: Delayed gen-1 recovery completion in SAME project never overwrites gen-2 recovery metadata
  // -------------------------------------------------------------------------
  it('M07: delayed same-project gen-1 recovery response leaves gen-2 recovery metadata untouched', async () => {
    vi.useFakeTimers();
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', paths: ['/tmp/d.bam'], data_type: 'bam', color: '#2563eb' } as never],
      panels: [{ id: 'p1', datasetId: 'ds1', stateKey: 'ds1', contentType: 'dataset', collapsed: false } as never],
    } as never);
    useCheckpointStore.setState({
      initialized: true,
      projectId: 'proj-same',
      recovery: {
        project_id: 'proj-same',
        updated_at: '2026-12-22T01:00:00Z',
        content_digest: 'digest-gen1',
        summary: { dataset_count: 1 },
      },
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-same',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      checkpoints: [],
      recovery: useCheckpointStore.getState().recovery,
    });

    let resolveGen1Save!: (val: any) => void;
    const saveSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot').mockImplementationOnce(
      () => new Promise(r => { resolveGen1Save = r; }),
    );

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    await act(async () => {
      root = createRoot(container);
      root.render(<BridgeHost />);
      await Promise.resolve();
    });

    // 1) Edit at gen 1 -> debounce fires -> gen-1 recovery save in flight
    await act(async () => {
      useBrowserStore.setState({ start: 47515000, end: 47519000 } as never);
      await vi.advanceTimersByTimeAsync(16_000);
    });
    expect(saveSpy).toHaveBeenCalledTimes(1);

    // 2) Same-project replacement to gen 2 with newer gen-2 recovery metadata!
    await act(async () => {
      setWorkspaceGeneration(2);
      observeWorkspaceGeneration(2);
      useCheckpointStore.setState({
        recovery: {
          project_id: 'proj-same',
          updated_at: '2026-12-22T05:00:00Z',
          content_digest: 'digest-gen2-fresh',
          summary: { dataset_count: 1 },
        },
      });
    });

    // 3) Resolve delayed gen-1 save -> MUST NOT overwrite gen-2 recovery metadata!
    await act(async () => {
      resolveGen1Save({
        success: true,
        skipped: false,
        project_id: 'proj-same',
        recovery: {
          project_id: 'proj-same',
          updated_at: '2026-12-22T02:00:00Z',
          content_digest: 'digest-gen1-stale',
          summary: { dataset_count: 1 },
        },
      });
      await Promise.resolve();
    });

    expect(useCheckpointStore.getState().recovery?.content_digest).toBe('digest-gen2-fresh');
  });

  // -------------------------------------------------------------------------
  // M08: Joined hydration never leaves busy permanently stuck as 'restoring'
  // -------------------------------------------------------------------------
  it('M08: joined hydration releases busy cleanly and never leaves busy stuck as restoring', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    let resolveApply!: () => void;
    const p1 = runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2 }),
      async () => {
        await new Promise<void>(r => { resolveApply = r; });
        return { result: {}, verification: { verified: true } };
      },
      { verified: false },
    );
    const p2 = runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2 }),
      async () => ({ result: {}, verification: { verified: true } }),
      { verified: false },
    );
    await vi.waitFor(() => expect(typeof resolveApply).toBe('function'));
    resolveApply();
    const [o1, o2] = await Promise.all([p1, p2]);
    expect(o1.joinedInFlight).toBeUndefined();
    expect(o2.joinedInFlight).toBe(true);

    // Also verify checkpointStore.restoreById releases busy even if noteRestored bumps restoreFinalizationSeq mid-refresh!
    vi.spyOn(checkpointsApi, 'restoreCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 3,
      verification: { verified: true, panels: {}, timedOut: false },
      checkpoint: {
        id: 'cp-m08',
        project_id: 'proj-r7test01',
        name: 'M08',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        kind: 'manual',
        summary: {},
        logical_bytes: 10,
        stored_bytes: 10,
        pinned: false,
      },
    } as never);
    vi.spyOn(useCheckpointStore.getState(), 'refresh').mockImplementation(async () => {
      useCheckpointStore.getState().noteRestored('cp-m08', { workspaceGeneration: 3 });
    });

    await useCheckpointStore.getState().restoreById('cp-m08', { skipAutoBackup: true });
    expect(useCheckpointStore.getState().busy).toBeNull();
  });

  // -------------------------------------------------------------------------
  // M09: Observing generation 1 before delayed empty gen-1 /api/datasets STILL dispatches auto-reopen
  // -------------------------------------------------------------------------
  it('M09: cold null -> 1 generation observation before empty gen-1 /api/datasets still dispatches auto-reopen', async () => {
    vi.useFakeTimers();
    // Cold mount: applied and observed generations start as NULL!
    setLastSessionPreference('reopen');

    let resolveDatasets!: (resp: Response) => void;
    const datasetsPromise = new Promise<Response>(r => { resolveDatasets = r; });
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) return datasetsPromise;
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify(makeServerRecoveryStatus().launch), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue(makeServerRecoveryStatus());
    const restoreRecSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreRecoveryByProject').mockResolvedValue({
      restored: true,
      verified: true,
    });

    await act(async () => {
      root = createRoot(container);
      root.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });

    // Checkpoint listing observes generation 1 BEFORE /api/datasets resolves!
    observeWorkspaceGeneration(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
      resolveDatasets(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(1);
  });

  // -------------------------------------------------------------------------
  // M12: Recovery-status retry continues past 3 failures and reconciles once healthy
  // -------------------------------------------------------------------------
  it('M12: recovery-status retry does not stop permanently after 3 failures and clears unknown once healthy', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), { status: 200 }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify(makeServerRecoveryStatus().launch), { status: 200 }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);

    let attempts = 0;
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockImplementation(async () => {
      attempts += 1;
      // Fail initial + first 3 retries (4 consecutive failures), succeed on 5th!
      if (attempts <= 4) throw new Error('temporary outage');
      return makeServerRecoveryStatus('proj-r7srv01', false);
    });

    await act(async () => {
      root = createRoot(container);
      root.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(attempts).toBeGreaterThanOrEqual(4);
    expect(useCheckpointStore.getState().serverRecoveryStatusUnknown).toBe(true);

    // Advance another 35s -> 5th retry fires and clears serverRecoveryStatusUnknown!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(35_000);
    });
    expect(attempts).toBeGreaterThanOrEqual(5);
    expect(useCheckpointStore.getState().serverRecoveryStatusUnknown).toBe(false);
  });

  // -------------------------------------------------------------------------
  // M13: Late recovery-provided launch info registers heartbeat even when /api/session/launch failed
  // -------------------------------------------------------------------------
  it('M13: late recovery-provided launch info with no offer still registers tab presence heartbeat', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), { status: 200 }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.reject(new Error('launch endpoint unavailable'));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);

    let resolveRec!: (st: checkpointsApi.CheckpointRecoveryStatus) => void;
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockReturnValue(new Promise(r => { resolveRec = r; }));

    await act(async () => {
      root = createRoot(container);
      root.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    // Let IDB settle while /api/session/launch has failed and recovery-status is still pending
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    // Now delayed recovery-status returns launch info with NO recovery offer!
    await act(async () => {
      resolveRec(makeServerRecoveryStatus('proj-r7srv01', false));
      await vi.advanceTimersByTimeAsync(500);
    });

    const beatKeys = Object.keys(localStorage).filter(k => k.startsWith('fiberbrowser.liveTab.'));
    expect(beatKeys.length).toBeGreaterThanOrEqual(1);
    const beatPayload = JSON.parse(localStorage.getItem(beatKeys[0]) || '{}');
    expect(beatPayload.bootId).toBe('boot-r7-cur');
  });
});
