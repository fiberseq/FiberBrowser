/**
 * Automated regression suite covering ALL frontend findings from Round 5 audit:
 * N2 (deferred & rejected /api/datasets), R5-5 (late IDB after server restore),
 * H9 (reference/annotation protectable work + active_jobs_running fail-closed consent),
 * R4-3 (edit bound to original CAS token across metadata refresh & invalidated across project switch),
 * H8 (cross-project failed recovery never inherits prior digest),
 * R5-4 (SessionRestoreHost & restoreRecoveryByProject project header propagation),
 * R5-7 (superseded session import suppresses event/broadcast + stale peer broadcast preserves dirty state),
 * R5-10 (rejected HTTP 409 ACK is not cached as delivered).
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
} from './workspaceGeneration';
import {
  acknowledgeHydrationOnce,
  resetHydrationCoordinatorForTests,
} from './hydrationCoordinator';
import {
  broadcastWorkspaceReplaced,
  closeCheckpointSyncChannelForTests,
} from './windowSync';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import { SessionRestoreHost } from '../../components/controls/sidebar/file/SessionRestoreHost';
import {
  launchOfferPending,
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
  setLastSessionPreference,
} from '../../utils/launchSession';
import {
  requestSessionRestore,
  SESSION_RESTORED_EVENT,
} from '../../utils/sessionRestore';
import * as checkpointsApi from '../../api/checkpoints';
import * as historyStorage from '../../stores/historyStorage';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeServerRecoveryStatus(projectId = 'proj-r5srv01') {
  return {
    success: true,
    project_id: projectId,
    launch: {
      boot_id: 'boot-current',
      previous_exit: 'clean',
      previous_boot_id: 'boot-prev',
    },
    recovery: {
      project_id: projectId,
      updated_at: '2026-12-22T00:00:00Z',
      boot_id: 'boot-prev',
      content_digest: 'digest-prev-1',
      summary: { dataset_count: 1, panel_count: 1 },
    },
    checkpoints_count: 1,
    projects: [],
  };
}

describe('Checkpoints Phase 2 Round 5 frontend regressions', () => {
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
      projectId: 'proj-r5test01',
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
  // N2: Slow or failing /api/datasets NEVER authorizes automatic workspace replacement
  // -------------------------------------------------------------------------
  it('N2-A: deferred /api/datasets past 600ms holds server auto-reopen until startup workspace is confirmed empty', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');

    let resolveDatasets!: (resp: Response) => void;
    const datasetsPromise = new Promise<Response>(r => { resolveDatasets = r; });

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) return datasetsPromise;
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify(makeServerRecoveryStatus().launch), { status: 200 }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));

    vi.spyOn(historyStorage, 'loadAutoSave').mockImplementation(() => new Promise(() => {}));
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
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);

    // Resolve /api/datasets with a CLI-loaded dataset -> STILL 0 server restore calls!
    await act(async () => {
      resolveDatasets(new Response(JSON.stringify({ datasets: [{ id: 'cli-1' }] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);
  });

  it('N2-A2: deferred /api/datasets resolving empty AFTER 600ms then dispatches server auto-reopen once', async () => {
    vi.useFakeTimers();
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

    vi.spyOn(historyStorage, 'loadAutoSave').mockImplementation(() => new Promise(() => {}));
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
      await vi.advanceTimersByTimeAsync(600);
    });
    // Still unknown -> held back!
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);

    // Now /api/datasets confirms empty startup workspace -> dispatches exactly once!
    await act(async () => {
      resolveDatasets(new Response(JSON.stringify({ datasets: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(1);
  });

  it('N2-B: rejected /api/datasets demotes auto-reopen to manual reopen and never auto-restores', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) return Promise.reject(new Error('network down'));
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
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);
  });

  // -------------------------------------------------------------------------
  // R5-5: Late IndexedDB completion never re-enables launchOfferPending after server restore
  // -------------------------------------------------------------------------
  it('R5-5: late IndexedDB resolution after completed server auto-reopen keeps launchOfferPending false', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');

    let resolveIdb!: (entry: historyStorage.AutoSaveEntry | null) => void;
    const idbPromise = new Promise<historyStorage.AutoSaveEntry | null>(r => { resolveIdb = r; });

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [] }), {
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

    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(idbPromise);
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
    expect(restoreRecSpy).toHaveBeenCalledTimes(1);
    expect(launchOfferPending()).toBe(false);
    expect(useCheckpointStore.getState().serverRecoveryOfferActive).toBe(false);

    // Delayed IndexedDB resolves AFTER server recovery already succeeded
    await act(async () => {
      resolveIdb({
        bootId: 'boot-prev',
        timestamp: Date.now() - 5000,
        acted: true,
        state: {
          datasets: [{ id: 'idb-ds', label: 'IDB', paths: ['/idb.bam'], color: '#000', data_type: 'bam' }],
          chrom: 'chr19',
          start: 100,
          end: 200,
        } as never,
      });
      await vi.advanceTimersByTimeAsync(200);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(1);
    expect(launchOfferPending()).toBe(false);
    expect(useCheckpointStore.getState().serverRecoveryOfferActive).toBe(false);
  });

  // -------------------------------------------------------------------------
  // H9: Reference/annotation/track work protectable & active_jobs_running fails closed on dirty/unverified retry
  // -------------------------------------------------------------------------
  it('H9-A: reference, track, and annotation-only work triggers safety backup on recovery retry even with skipAutoBackup', async () => {
    useBrowserStore.setState({
      datasets: [],
      panels: [],
      fastaPath: '/data/custom.fa',
      orthogonalTracks: [{ id: 't1', label: 'Signal', path: '/data/t1.bw' }] as never,
      annotationFiles: [{ id: 'a1', label: 'Genes', path: '/data/a1.bb' }] as never,
    } as never);
    expect(workspaceHasProtectableWork(useBrowserStore.getState())).toBe(true);

    useCheckpointStore.setState({ verificationFailed: true });
    useCheckpointStore.getState().noteLocalChange();

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: false,
      checkpointId: null,
    });
    const restoreApiSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot').mockResolvedValue({
      success: true,
      project_id: 'proj-r5test01',
      workspace_generation: 2,
      verification: { verified: true, panels: {}, timedOut: false },
      payload: {} as never,
    });

    const res = await useCheckpointStore.getState().restoreRecoveryByProject('proj-r5test01', {
      skipAutoBackup: true,
    });
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    expect(restoreApiSpy).not.toHaveBeenCalled();
    expect(res.restored).toBe(false);
  });

  it('H9-B: active_jobs_running failure during dirty/unverified recovery retry fails closed or prompts for consent', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', paths: ['/tmp/d.bam'], data_type: 'bam', color: '#2563eb' } as never],
    } as never);
    useCheckpointStore.setState({
      dirtySinceCheckpoint: true,
      verificationFailed: true,
      autoPromptHostMounted: false,
    });

    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValue(
      Object.assign(new Error('Analysis jobs running'), {
        code: 'active_jobs_running',
        category: 'active_job',
        status: 409,
      }),
    );
    const restoreApiSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot');

    // No prompt host -> MUST fail closed!
    const res1 = await useCheckpointStore.getState().restoreRecoveryByProject('proj-r5test01', {
      skipAutoBackup: true,
    });
    expect(res1.restored).toBe(false);
    expect(restoreApiSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().error?.code).toBe('active_jobs_running');

    // Prompt host mounted -> MUST pause on autoFailurePrompt waiting for explicit consent!
    useCheckpointStore.setState({ autoPromptHostMounted: true, error: null });
    const pending = useCheckpointStore.getState().restoreRecoveryByProject('proj-r5test01', {
      skipAutoBackup: true,
    });
    await vi.waitFor(() => {
      expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    });
    expect(restoreApiSpy).not.toHaveBeenCalled();
    useCheckpointStore.getState().resolveAutoFailurePrompt(false);
    const res2 = await pending;
    expect(res2.restored).toBe(false);
    expect(restoreApiSpy).not.toHaveBeenCalled();
  });

  // -------------------------------------------------------------------------
  // R4-3: Pending edit keeps original CAS token across metadata refresh & invalidates across project switch
  // -------------------------------------------------------------------------
  it('R4-3: pending recovery write preserves original CAS token across refresh and aborts across project switch', async () => {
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
        content_digest: 'digest-A',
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
      recovery: {
        project_id: 'proj-A',
        updated_at: '2026-12-22T01:00:00Z',
        content_digest: 'digest-A',
        summary: { dataset_count: 1 },
      },
    });
    const saveRecSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot').mockRejectedValue(
      Object.assign(new Error('Recovery snapshot changed'), { code: 'recovery_changed', status: 409 }),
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

    // Repro A: Make local edit under token A -> peer metadata refresh adopts token B -> timer fires
    await act(async () => {
      useBrowserStore.setState({ start: 47515000, end: 47519000 } as never);
    });
    await act(async () => {
      useCheckpointStore.setState({
        recovery: {
          project_id: 'proj-A',
          updated_at: '2026-12-22T02:00:00Z',
          content_digest: 'digest-B',
          summary: { dataset_count: 1 },
        },
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(16_000);
    });
    expect(saveRecSpy).toHaveBeenCalledTimes(1);
    expect(saveRecSpy).toHaveBeenCalledWith(expect.objectContaining({
      expectedProjectId: 'proj-A',
      expectedDigest: 'digest-A',
      expectedUpdatedAt: '2026-12-22T01:00:00Z',
    }));
    expect(useCheckpointStore.getState().error?.code).toBe('recovery_changed');

    // Repro B: Schedule edit under project A -> switch to project B before debounce timer fires -> ZERO writes!
    saveRecSpy.mockClear();
    useCheckpointStore.setState({ error: null });
    await act(async () => {
      useBrowserStore.setState({ start: 47516000, end: 47520000 } as never);
    });
    await act(async () => {
      useCheckpointStore.setState({
        projectId: 'proj-B',
        recovery: {
          project_id: 'proj-B',
          updated_at: '2026-12-22T03:00:00Z',
          content_digest: 'digest-proj-B',
          summary: { dataset_count: 1 },
        },
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(saveRecSpy).not.toHaveBeenCalled();
  });

  // -------------------------------------------------------------------------
  // H8: Cross-project failed recovery NEVER inherits previous project's digest
  // -------------------------------------------------------------------------
  it('H8: noteRestored never inherits expectedDigest from a previous project warning', () => {
    const failedVer = { verified: false, panels: {}, timedOut: true };
    useCheckpointStore.getState().noteRestored(null, {
      isRecovery: true,
      projectId: 'proj-A',
      workspaceGeneration: 2,
      expectedDigest: 'aaa',
      expectedUpdatedAt: 'timeA',
      verification: failedVer,
    });
    expect(useCheckpointStore.getState().lastVerificationWarning?.expectedDigest).toBe('aaa');

    useCheckpointStore.getState().noteRestored(null, {
      isRecovery: true,
      projectId: 'proj-B',
      workspaceGeneration: 3,
      expectedDigest: null,
      expectedUpdatedAt: 'timeB',
      verification: failedVer,
    });
    const warn = useCheckpointStore.getState().lastVerificationWarning;
    expect(warn?.projectId).toBe('proj-B');
    expect(warn?.expectedDigest).toBeNull();
    expect(warn?.expectedUpdatedAt).toBe('timeB');
  });

  // -------------------------------------------------------------------------
  // R5-4 & R5-7: SessionRestoreHost sends X-FiberBrowser-Project-Id and suppresses stale completion/broadcast
  // -------------------------------------------------------------------------
  it('R5-4 & R5-7: SessionRestoreHost binds initiating project header and suppresses events on superseded import', async () => {
    setWorkspaceGeneration(1);
    useCheckpointStore.setState({
      projectId: 'proj-init-A',
      autoPromptHostMounted: false,
    });

    const recordedHeaders: Record<string, string>[] = [];
    let resolveImport!: (resp: Response) => void;
    const importPromise = new Promise<Response>(r => { resolveImport = r; });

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
        recordedHeaders.push(hdrs);
        return importPromise;
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));

    const restoredEvents: Event[] = [];
    const listener = (e: Event) => restoredEvents.push(e);
    window.addEventListener(SESSION_RESTORED_EVENT, listener);

    await act(async () => {
      root = createRoot(container);
      root.render(<SessionRestoreHost />);
    });

    const outcomePromise = requestSessionRestore({
      version: '2.0',
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      datasets: [],
    });

    await vi.waitFor(() => {
      expect(recordedHeaders.length).toBe(1);
    });
    // R5-4: Outgoing request carries BOTH generation AND originating project header!
    expect(recordedHeaders[0]['X-FiberBrowser-Workspace-Generation']).toBe('1');
    expect(recordedHeaders[0]['X-FiberBrowser-Project-Id']).toBe('proj-init-A');

    // R5-7: Observe generation 3 before gen 2 import completes -> MUST report restored: false & 0 events!
    observeWorkspaceGeneration(3);
    resolveImport(new Response(JSON.stringify({
      success: true,
      workspace_generation: 2,
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      datasets: [],
      results: {},
    }), { status: 200 }));

    const outcome = await outcomePromise;
    window.removeEventListener(SESSION_RESTORED_EVENT, listener);
    expect(outcome.restored).toBe(false);
    expect(restoredEvents.length).toBe(0);

    // R5-4 recovery path: restoreRecoveryByProject sends originating project header separately from source project_id!
    let recReq: { headers: Record<string, string>; body: Record<string, unknown> } | null = null;
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/checkpoints/recovery/restore')) {
        recReq = {
          headers: (init?.headers ?? {}) as Record<string, string>,
          body: JSON.parse(String(init?.body ?? '{}')),
        };
        return Promise.resolve(new Response(JSON.stringify({ code: 'project_switched', message: 'Switched' }), { status: 409 }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    }));
    await useCheckpointStore.getState().restoreRecoveryByProject('proj-source-B', { skipAutoBackup: true });
    expect(recReq).not.toBeNull();
    expect(recReq!.headers['X-FiberBrowser-Project-Id']).toBe('proj-init-A');
    expect(recReq!.body.project_id).toBe('proj-source-B');
    expect(recReq!.body.expected_project_id).toBe('proj-init-A');
  });

  it('R5-7: stale peer workspace-replaced broadcast does not clear local dirty state', async () => {
    setWorkspaceGeneration(3);
    observeWorkspaceGeneration(3);
    useCheckpointStore.setState({
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 4,
    });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r5test01',
      active_checkpoint_id: null,
      workspace_generation: 3,
      checkpoint_revision: 1,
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

    // Deliver stale gen-2 broadcast via localStorage fallback / channel
    await act(async () => {
      broadcastWorkspaceReplaced({
        workspaceGeneration: 2,
        checkpointName: 'Stale gen 2',
      });
      // Dispatch storage event from another window with stale gen 2
      window.dispatchEvent(new StorageEvent('storage', {
        key: 'fiberbrowser:checkpoint-sync',
        newValue: JSON.stringify({
          type: 'workspace-replaced',
          sender: 'other-window',
          workspaceKey: 'main',
          workspaceGeneration: 2,
          checkpointName: 'Stale gen 2',
          ts: Date.now(),
        }),
      }));
    });

    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().changeCountSinceCheckpoint).toBe(4);
    expect(useCheckpointStore.getState().externalReplaceNotice).toBeNull();
  });

  // -------------------------------------------------------------------------
  // R5-10: Rejected HTTP 409 ACK is NOT cached as delivered; subsequent retry POSTs again
  // -------------------------------------------------------------------------
  it('R5-10: rejected HTTP 409 restore_ack is not cached as delivered and allows retry', async () => {
    let postCount = 0;
    vi.stubGlobal('fetch', vi.fn(() => {
      postCount += 1;
      if (postCount === 1) {
        return Promise.resolve(new Response(JSON.stringify({ success: false, matched: false }), { status: 409 }));
      }
      return Promise.resolve(new Response(JSON.stringify({ success: true, matched: true, op_id: 'op-r5-10' }), { status: 200 }));
    }));

    const first = await acknowledgeHydrationOnce(
      () => checkpointsApi.acknowledgeBrowserRestore({ op_id: 'op-r5-10', workspace_generation: 2 }),
      { opId: 'op-r5-10', workspaceGeneration: 2 },
    );
    expect(first).toBe(false);
    expect(postCount).toBe(1);

    // Retry MUST actually POST again (not suppressed by false caching!) and succeed!
    const second = await acknowledgeHydrationOnce(
      () => checkpointsApi.acknowledgeBrowserRestore({ op_id: 'op-r5-10', workspace_generation: 2 }),
      { opId: 'op-r5-10', workspaceGeneration: 2 },
    );
    expect(second).toBe(true);
    expect(postCount).toBe(2);

    // Third call after confirmed acceptance IS deduplicated
    const third = await acknowledgeHydrationOnce(
      () => checkpointsApi.acknowledgeBrowserRestore({ op_id: 'op-r5-10', workspace_generation: 2 }),
      { opId: 'op-r5-10', workspaceGeneration: 2 },
    );
    expect(third).toBe(false);
    expect(postCount).toBe(2);
  });
});
