/**
 * Automated regression suite covering ALL frontend findings from Round 6 audit:
 * N2 (startup /api/datasets bound to generation + requireEmptyWorkspace on auto-reopen),
 * H9 (Hub / selectedFeatures protectable work on dirty recovery retry),
 * R4-3 (in-flight project-A recovery completion isolated from project-B switch & edits),
 * R5-4 (cold SessionRestoreHost carries safety backup project_id before refresh settles),
 * R5-5 (IDB recovery preserves recovery-status reconciliation retry to clear serverRecoveryStatusUnknown),
 * R5-10 (malformed HTTP 200 `{}` / truncated JSON / HTML ACKs never cached as delivered),
 * R6-3 (stale restore/recovery finalization after refresh never overwrites newer project/dirty/warning state),
 * R6-4 (ACK retry on cached hydration outcome does not repeat noteRestored or clear post-hydration edits),
 * R6-5 (early server auto-reopen completing before IDB still registers tab presence heartbeat).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import { workspaceHasProtectableWork } from './summary';
import {
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
  observePendingCheckpointOp,
} from './workspaceGeneration';
import {
  acknowledgeHydrationOnce,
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
} from '../../utils/launchSession';
import { requestSessionRestore } from '../../utils/sessionRestore';
import * as checkpointsApi from '../../api/checkpoints';
import * as historyStorage from '../../stores/historyStorage';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import { stopTabHeartbeat } from '../../utils/tabPresence';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeServerRecoveryStatus(projectId = 'proj-r6srv01') {
  return {
    success: true,
    project_id: projectId,
    launch: {
      boot_id: 'boot-r6-cur',
      previous_exit: 'clean',
      previous_boot_id: 'boot-r6-prev',
    },
    recovery: {
      project_id: projectId,
      updated_at: new Date().toISOString(),
      boot_id: 'boot-r6-prev',
      content_digest: 'digest-r6-prev',
      summary: { dataset_count: 1, panel_count: 1 },
    },
    checkpoints_count: 1,
    projects: [],
  };
}

describe('Checkpoints Phase 2 Round 6 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root | null = null;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    localStorage.clear();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    closeCheckpointSyncChannelForTests();
    resetLaunchInfoForTests();
    resetLaunchOfferForTests();
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: false,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r6test01',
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
  // N2: Delayed empty gen-1 /api/datasets never dispatches auto-reopen after generation advances to 2
  // -------------------------------------------------------------------------
  it('N2: delayed empty gen-1 /api/datasets cancels auto-reopen if workspace generation advanced to 2', async () => {
    vi.useFakeTimers();
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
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
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);

    // Advance workspace generation to 2 BEFORE the original empty gen-1 /api/datasets returns!
    setWorkspaceGeneration(2);
    observeWorkspaceGeneration(2);
    await act(async () => {
      resolveDatasets(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);
  });

  // -------------------------------------------------------------------------
  // H9: Dataset-free Hub & selectedFeatures work triggers safety backup on recovery retry
  // -------------------------------------------------------------------------
  it('H9: dirty Hub and selectedFeatures work triggers safety backup on failed-verification recovery retry', async () => {
    useBrowserStore.setState({
      datasets: [],
      panels: [],
      selectedFeatures: [{ id: 'f1', chrom: 'chr19', start: 100, end: 200 }] as never,
      featureHub: { scans: [], ui: {}, anchors: [{ id: 'a1' }], selected: [], assocRuns: [] } as never,
    } as never);
    expect(workspaceHasProtectableWork(useBrowserStore.getState())).toBe(true);

    useCheckpointStore.setState({ verificationFailed: true });
    useCheckpointStore.getState().noteLocalChange();

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: false,
      checkpointId: null,
    });
    const restoreApiSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot');

    const res = await useCheckpointStore.getState().restoreRecoveryByProject('proj-r6test01', {
      skipAutoBackup: true,
    });
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    expect(restoreApiSpy).not.toHaveBeenCalled();
    expect(res.restored).toBe(false);
  });

  // -------------------------------------------------------------------------
  // R4-3: In-flight recovery save from project A never overwrites project B metadata or suppresses B's write
  // -------------------------------------------------------------------------
  it('R4-3: delayed in-flight recovery save from project A leaves project B metadata untouched and lets B flush', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', paths: ['/tmp/d.bam'], data_type: 'bam', color: '#2563eb' } as never],
      panels: [{ id: 'p1', datasetId: 'ds1', stateKey: 'ds1', contentType: 'dataset', collapsed: false } as never],
    } as never);
    useCheckpointStore.setState({
      initialized: true,
      projectId: 'proj-A',
      recovery: {
        project_id: 'proj-A',
        updated_at: '2026-12-22T01:00:00Z',
        content_digest: 'digest-A1',
        summary: { dataset_count: 1 },
      },
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-A',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      checkpoints: [],
      recovery: useCheckpointStore.getState().recovery,
    });

    let resolveSaveA!: (val: { success: boolean; skipped: boolean; project_id: string; recovery: checkpointsApi.CheckpointRecoveryRecord }) => void;
    let callIdx = 0;
    const saveRecSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot').mockImplementation(async (opts) => {
      callIdx += 1;
      if (callIdx === 1) {
        return new Promise(r => { resolveSaveA = r; });
      }
      return {
        success: true,
        skipped: false,
        project_id: opts?.expectedProjectId ?? 'proj-B',
        recovery: {
          project_id: 'proj-B',
          updated_at: '2026-12-22T04:00:00Z',
          content_digest: 'digest-B2',
          summary: { dataset_count: 1 },
        },
      };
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

    // 1) Edit project A -> debounce fires -> save A is in flight
    await act(async () => {
      useBrowserStore.setState({ start: 47515000, end: 47519000 } as never);
      await vi.advanceTimersByTimeAsync(16_000);
    });
    expect(saveRecSpy).toHaveBeenCalledTimes(1);

    // 2) Switch to project B with its own recovery metadata, and make an edit in B!
    await act(async () => {
      useCheckpointStore.setState({
        projectId: 'proj-B',
        recovery: {
          project_id: 'proj-B',
          updated_at: '2026-12-22T03:00:00Z',
          content_digest: 'digest-B1',
          summary: { dataset_count: 1 },
        },
      });
    });
    await act(async () => {
      useBrowserStore.setState({ start: 47516000, end: 47520000 } as never);
    });

    // 3) Resolve stale project-A response -> MUST NOT overwrite B's metadata!
    await act(async () => {
      resolveSaveA({
        success: true,
        skipped: false,
        project_id: 'proj-A',
        recovery: {
          project_id: 'proj-A',
          updated_at: '2026-12-22T02:00:00Z',
          content_digest: 'digest-A2',
          summary: { dataset_count: 1 },
        },
      });
      await Promise.resolve();
    });
    expect(useCheckpointStore.getState().projectId).toBe('proj-B');
    expect(useCheckpointStore.getState().recovery?.project_id).toBe('proj-B');
    expect(useCheckpointStore.getState().recovery?.content_digest).toBe('digest-B1');

    // 4) Advance timers -> project B's edit flushes cleanly with B's expected token!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(saveRecSpy).toHaveBeenCalledTimes(2);
    expect(saveRecSpy).toHaveBeenLastCalledWith(expect.objectContaining({
      expectedProjectId: 'proj-B',
      expectedDigest: 'digest-B1',
      expectedUpdatedAt: '2026-12-22T03:00:00Z',
    }));
    expect(useCheckpointStore.getState().recovery?.content_digest).toBe('digest-B2');
  });

  // -------------------------------------------------------------------------
  // R5-4: Cold frontend SessionRestoreHost propagates safety backup's project_id before refresh settles
  // -------------------------------------------------------------------------
  it('R5-4: cold SessionRestoreHost sends X-FiberBrowser-Project-Id from safety backup even while refresh is pending', async () => {
    setWorkspaceGeneration(2);
    useBrowserStore.setState({ fastaPath: '/data/ref.fa', hasFasta: true } as never);
    useCheckpointStore.setState({
      projectId: null,
      autoPromptHostMounted: true,
    });

    // Hold listCheckpoints refresh indefinitely while safety checkpoint succeeds with proj-cold-A
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockImplementation(() => new Promise(() => {}));
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockResolvedValue({
      success: true,
      workspace_generation: 2,
      checkpoint_revision: 1,
      checkpoint: {
        id: 'cp-safety1',
        project_id: 'proj-cold-A',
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
          workspace_generation: 3,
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
    expect(importHeaders[0]['X-FiberBrowser-Workspace-Generation']).toBe('2');
    expect(importHeaders[0]['X-FiberBrowser-Project-Id']).toBe('proj-cold-A');
  });

  // -------------------------------------------------------------------------
  // R5-5: IDB recovery preserves server recovery status retry so serverRecoveryStatusUnknown clears
  // -------------------------------------------------------------------------
  it('R5-5: IDB recovery completing during transient recovery-status outage still reconciles serverRecoveryStatusUnknown', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify(makeServerRecoveryStatus().launch), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
      }
      return Promise.resolve(new Response(JSON.stringify({ success: true }), { status: 200 }));
    }));

    let recCalls = 0;
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockImplementation(async () => {
      recCalls += 1;
      if (recCalls === 1) throw new Error('transient 503');
      return makeServerRecoveryStatus();
    });
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue({
      bootId: 'boot-r6-prev',
      timestamp: Date.now() - 5000,
      acted: true,
      state: {
        datasets: [],
        chrom: 'chr19',
        start: 100,
        end: 200,
      } as never,
    });

    await act(async () => {
      root = createRoot(container);
      root.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(recCalls).toBe(1);
    expect(useCheckpointStore.getState().serverRecoveryStatusUnknown).toBe(true);

    // Advance past the 5s retry delay -> retry fires & clears serverRecoveryStatusUnknown!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6_000);
    });
    expect(recCalls).toBeGreaterThanOrEqual(2);
    expect(useCheckpointStore.getState().serverRecoveryStatusUnknown).toBe(false);
  });

  // -------------------------------------------------------------------------
  // R5-10: Malformed HTTP 200 responses ({}, truncated JSON, HTML) are NOT cached as delivered ACKs
  // -------------------------------------------------------------------------
  it('R5-10: malformed HTTP 200 ACK responses are treated as retryable failures and never cached', async () => {
    for (const [idx, body] of ['{}', '{"success":tr', '<html>ok</html>'].entries()) {
      resetHydrationCoordinatorForTests();
      let postCount = 0;
      vi.stubGlobal('fetch', vi.fn(() => {
        postCount += 1;
        return Promise.resolve(new Response(body, { status: 200 }));
      }));
      const opId = `op-malformed-${idx}`;
      const r1 = await acknowledgeHydrationOnce(
        () => checkpointsApi.acknowledgeBrowserRestore({ op_id: opId, workspace_generation: 2 }),
        { opId, workspaceGeneration: 2 },
      );
      const r2 = await acknowledgeHydrationOnce(
        () => checkpointsApi.acknowledgeBrowserRestore({ op_id: opId, workspace_generation: 2 }),
        { opId, workspaceGeneration: 2 },
      );
      expect(r1).toBe(false);
      expect(r2).toBe(false);
      expect(postCount).toBe(2);
    }
  });

  // -------------------------------------------------------------------------
  // R6-3: Delayed restoreRecoveryByProject refresh completion never overwrites newer project/dirty/warning state
  // -------------------------------------------------------------------------
  it('R6-3: delayed recovery refresh never overwrites newer project B, dirty state, or verification warning', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    useCheckpointStore.setState({ projectId: 'proj-A' });

    vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot').mockResolvedValue({
      success: true,
      project_id: 'proj-A',
      workspace_generation: 2,
      verification: { verified: true, panels: {}, timedOut: false },
      payload: { checkpoint: { name: 'Recovered', updated_at: 'tA' } } as never,
    });

    let resolveRefresh!: () => void;
    vi.spyOn(useCheckpointStore.getState(), 'refresh').mockImplementation(
      () => new Promise<void>(r => { resolveRefresh = r; }),
    );

    const pending = useCheckpointStore.getState().restoreRecoveryByProject('proj-A', { skipAutoBackup: true });
    await vi.waitFor(() => {
      expect(typeof resolveRefresh).toBe('function');
    });

    // Advance workspace to gen 3 in project B with failed verification and local edit!
    observeWorkspaceGeneration(3);
    setWorkspaceGeneration(3);
    useCheckpointStore.setState({
      projectId: 'proj-B',
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 2,
      verificationFailed: true,
    });

    resolveRefresh();
    const res = await pending;
    expect(res.restored).toBe(false);
    expect(useCheckpointStore.getState().projectId).toBe('proj-B');
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().verificationFailed).toBe(true);
  });

  // -------------------------------------------------------------------------
  // R6-4: ACK retry on cached hydration outcome does NOT clear post-hydration local edits
  // -------------------------------------------------------------------------
  it('R6-4: retrying a rejected restore_ack on cached hydration preserves post-hydration local edits', async () => {
    setWorkspaceGeneration(2);
    observeWorkspaceGeneration(2);
    // Pre-populate cached hydration outcome at generation 2
    await runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2, checkpoint: { id: 'cp-2', name: 'CP2' } }),
      async () => ({ result: {}, verification: { verified: true, panels: {}, timedOut: false } }),
      { verified: false, panels: {}, timedOut: false },
    );

    let ackCalls = 0;
    vi.spyOn(checkpointsApi, 'acknowledgeBrowserRestore').mockImplementation(async () => {
      ackCalls += 1;
      return ackCalls === 1 ? { accepted: false, stale: false } : { accepted: true };
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r6test01',
      active_checkpoint_id: 'cp-2',
      workspace_generation: 2,
      checkpoint_revision: 1,
      physical_bytes: 0,
      checkpoints: [],
    });

    const noteRestoredSpy = vi.spyOn(useCheckpointStore.getState(), 'noteRestored');

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }

    await act(async () => {
      root = createRoot(container);
      root.render(<BridgeHost />);
      await Promise.resolve();
    });

    // User makes a local edit AFTER generation 2 hydrated!
    useCheckpointStore.getState().noteLocalChange();
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);

    // Republish pending op for generation 2 twice (first fails retryably, second succeeds)
    await act(async () => {
      observePendingCheckpointOp({ op_id: 'op-retry-2', type: 'hydrate', workspace_generation: 2 });
      await new Promise(r => setTimeout(r, 20));
    });
    await act(async () => {
      observePendingCheckpointOp({ op_id: 'op-retry-2', type: 'hydrate', workspace_generation: 2 });
      await new Promise(r => setTimeout(r, 20));
    });

    expect(ackCalls).toBe(2);
    expect(noteRestoredSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
  });

  // -------------------------------------------------------------------------
  // R6-5: Early server auto-reopen completing before IDB still registers tab heartbeat
  // -------------------------------------------------------------------------
  it('R6-5: early server auto-reopen completing before IDB still registers tab presence heartbeat', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');

    let resolveIdb!: (entry: historyStorage.AutoSaveEntry | null) => void;
    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(new Promise(r => { resolveIdb = r; }));
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue(makeServerRecoveryStatus());
    vi.spyOn(useCheckpointStore.getState(), 'restoreRecoveryByProject').mockResolvedValue({
      restored: true,
      verified: true,
    });

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify(makeServerRecoveryStatus().launch), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));

    await act(async () => {
      root = createRoot(container);
      root.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    await act(async () => {
      resolveIdb(null);
      await vi.advanceTimersByTimeAsync(12_000);
    });

    const beatKeys = Object.keys(localStorage).filter(k => k.startsWith('fiberbrowser.liveTab.'));
    expect(beatKeys.length).toBeGreaterThanOrEqual(1);
    const beatPayload = JSON.parse(localStorage.getItem(beatKeys[0]) || '{}');
    expect(beatPayload.bootId).toBe('boot-r6-cur');
  });
});
