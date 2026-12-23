/**
 * Automated regression suite covering ALL frontend findings from Review R4 audit:
 * N2 (Repros A & B), M7 (hung launch), H6 (Repros A & B), H8, H9, R4-3, R4-4.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import { CheckpointDrawer } from './CheckpointDrawer';
import {
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
} from './workspaceGeneration';
import {
  resetHydrationCoordinatorForTests,
  runCoordinatedWork,
} from './hydrationCoordinator';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import {
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
  setLastSessionPreference,
} from '../../utils/launchSession';
import * as checkpointsApi from '../../api/checkpoints';
import * as historyStorage from '../../stores/historyStorage';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import type { CheckpointRecord } from '../../api/checkpoints';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<CheckpointRecord> = {}): CheckpointRecord {
  return {
    id: 'cp-r4test01',
    project_id: 'proj-r4test01',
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

describe('Checkpoints Phase 2 Review R4 frontend regressions', () => {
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
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: false,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r4test01',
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
  });

  afterEach(() => {
    vi.useRealTimers();
    if (root) {
      act(() => root!.unmount());
      root = null;
    }
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  // -------------------------------------------------------------------------
  // N2 Repro A: Superseded server auto-reopen timer is cancelled and never executes
  // -------------------------------------------------------------------------
  it('N2-A: late CLI startup dataset cancels queued server auto-reopen timer before it executes', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');
    useBrowserStore.setState({ datasets: [], panels: [] } as never);

    let resolveDatasets!: (resp: Response) => void;
    const datasetsPromise = new Promise<Response>(r => { resolveDatasets = r; });

    // Hold IDB so server recovery schedules its 250ms auto-reopen timer
    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(new Promise(() => {}));
    const restoreRecSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreRecoveryByProject').mockResolvedValue({
      restored: true,
      verified: true,
    });

    vi.stubGlobal('fetch', vi.fn((input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/datasets')) return datasetsPromise;
      if (url.includes('/api/checkpoints/recovery')) {
        return Promise.resolve(new Response(JSON.stringify({
          success: true,
          project_id: 'proj-r4n2a',
          launch: { boot_id: 'boot-2', previous_boot_id: 'boot-1', previous_exit: 'clean' },
          recovery: {
            project_id: 'proj-r4n2a',
            updated_at: new Date().toISOString(),
            boot_id: 'boot-1',
            state_ref: 'a'.repeat(64),
            content_digest: 'b'.repeat(64),
            summary: { dataset_count: 1, panel_count: 1, has_work: true },
          },
          checkpoints_count: 1,
          projects: [],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify({
          boot_id: 'boot-2',
          previous_boot_id: 'boot-1',
          previous_exit: 'clean',
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      return Promise.resolve(new Response(JSON.stringify({ success: true }), { status: 200 }));
    }));

    root = createRoot(container);
    await act(async () => {
      root!.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });

    // Advance 260ms so startupIdsBounded times out (250ms) and server schedules its 250ms auto-reopen timer
    await act(async () => {
      await vi.advanceTimersByTimeAsync(260);
    });
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);

    // Before the queued server auto-reopen timer fires, /api/datasets resolves with a CLI dataset!
    await act(async () => {
      resolveDatasets(new Response(JSON.stringify({
        datasets: [{ id: 'cli-ds' }],
        workspace_generation: 1,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      await vi.advanceTimersByTimeAsync(500);
    });

    // Queued server auto-reopen MUST NOT have executed!
    expect(restoreRecSpy).toHaveBeenCalledTimes(0);
  });

  // -------------------------------------------------------------------------
  // N2 Repro B: Single auto-restore owner prevents IDB from overwriting server auto-restore
  // -------------------------------------------------------------------------
  it('N2-B: late IDB auto-reopen does not run a second restore after server auto-reopen already claimed ownership', async () => {
    vi.useFakeTimers();
    setLastSessionPreference('reopen');
    useBrowserStore.setState({ datasets: [], panels: [] } as never);

    let resolveIdb!: (v: historyStorage.AutoSaveEntry | null) => void;
    vi.spyOn(historyStorage, 'loadAutoSave').mockReturnValue(new Promise(r => { resolveIdb = r; }));

    const calls: string[] = [];
    vi.spyOn(useCheckpointStore.getState(), 'restoreRecoveryByProject').mockImplementation(async () => {
      calls.push('SERVER');
      return { restored: true, verified: true };
    });

    vi.stubGlobal('fetch', vi.fn((input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        }));
      }
      if (url.includes('/api/checkpoints/recovery')) {
        return Promise.resolve(new Response(JSON.stringify({
          success: true,
          project_id: 'proj-r4n2b',
          launch: { boot_id: 'boot-2', previous_boot_id: 'boot-1', previous_exit: 'clean' },
          recovery: {
            project_id: 'proj-r4n2b',
            updated_at: new Date().toISOString(),
            boot_id: 'boot-1',
            state_ref: 'a'.repeat(64),
            content_digest: 'b'.repeat(64),
            summary: { dataset_count: 1, panel_count: 1, has_work: true },
          },
          checkpoints_count: 1,
          projects: [],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      if (url.includes('/api/session/launch')) {
        return Promise.resolve(new Response(JSON.stringify({
          boot_id: 'boot-2',
          previous_boot_id: 'boot-1',
          previous_exit: 'clean',
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      if (url.includes('/api/session/import')) {
        calls.push('IDB');
        return Promise.resolve(new Response(JSON.stringify({ success: true }), { status: 200 }));
      }
      return Promise.resolve(new Response(JSON.stringify({ success: true }), { status: 200 }));
    }));

    root = createRoot(container);
    await act(async () => {
      root!.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(350);
    });
    expect(calls).toEqual(['SERVER']);

    // Now delayed IDB resolves with an auto-reopenable clean-boot entry
    await act(async () => {
      resolveIdb({
        bootId: 'boot-1',
        timestamp: Date.now() - 5000,
        acted: true,
        state: {
          datasets: [{ id: 'idb-ds', label: 'IDB', paths: ['/idb.bam'], color: '#000', data_type: 'bam' }],
          chrom: 'chr19',
          start: 100,
          end: 200,
        } as never,
      });
      await vi.advanceTimersByTimeAsync(500);
    });

    // Strict single auto-restore owner: ONLY 'SERVER' ran, NEVER 'IDB'!
    expect(calls).toEqual(['SERVER']);
  });

  // -------------------------------------------------------------------------
  // M7: Hung /api/session/launch never blocks IDB crash recovery banner
  // -------------------------------------------------------------------------
  it('M7: hung /api/session/launch still lets IDB crash recovery banner appear after bounded wait', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [], panels: [] } as never);
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue({
      bootId: 'boot-old',
      timestamp: Date.now() - 10_000,
      acted: true,
      state: {
        datasets: [{ id: 'saved-ds', label: 'Saved', paths: ['/saved.bam'], color: '#000', data_type: 'bam' }],
        chrom: 'chr19',
        start: 1000,
        end: 2000,
        selectedPeaks: [1],
      } as never,
    });
    vi.stubGlobal('fetch', vi.fn((input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/session/launch')) return new Promise<Response>(() => {});
      if (url.includes('/api/datasets')) {
        return Promise.resolve(new Response(JSON.stringify({ datasets: [], workspace_generation: 1 }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        }));
      }
      if (url.includes('/api/checkpoints/recovery')) {
        return Promise.resolve(new Response(JSON.stringify({
          success: true,
          project_id: 'proj-m7',
          recovery: null,
          checkpoints_count: 0,
          projects: [],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      return Promise.resolve(new Response(JSON.stringify({ success: true }), { status: 200 }));
    }));

    root = createRoot(container);
    await act(async () => {
      root!.render(<CrashRecoveryBanner />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(350);
    });

    const banner = container.querySelector('[data-testid="crash-recovery-banner"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('Unsaved session found');
  });

  // -------------------------------------------------------------------------
  // H6 Repros A & B: Observing gen 3 during async apply OR before cached reuse yields stale & zero ACKs
  // -------------------------------------------------------------------------
  it('H6: observing newer generation during async applyPayload or before cached reuse marks stale and suppresses ACK', async () => {
    // Repro A: Suspend applyPayload at gen 2, observe gen 3, resolve gen 2 -> MUST be stale!
    let releaseApply!: () => void;
    const applyGate = new Promise<void>(r => { releaseApply = r; });

    const p2 = runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2 }),
      async () => {
        await applyGate;
        return { result: { ok: true }, verification: { verified: true } };
      },
      { verified: false },
    );

    // Give loadPayload a tick to enter applyPayload
    await new Promise(r => setTimeout(r, 5));
    observeWorkspaceGeneration(3);
    releaseApply();
    const outA = await p2;
    expect(outA.skippedStale).toBe(true);
    expect(outA.supersededByGeneration).toBe(3);

    // Repro B: Hydrate gen 2 cleanly (cached), then observe gen 3, then request gen 2 -> MUST be stale!
    resetHydrationCoordinatorForTests();
    resetWorkspaceGenerationForTests();
    const first = await runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2 }),
      async () => ({ result: { ok: true }, verification: { verified: true } }),
      { verified: false },
    );
    expect(first.skippedStale).toBeUndefined();
    observeWorkspaceGeneration(3);
    const cachedAfterNewGen = await runCoordinatedWork(
      2,
      async () => ({ workspace_generation: 2 }),
      async () => ({ result: { ok: true }, verification: { verified: true } }),
      { verified: false },
    );
    expect(cachedAfterNewGen.skippedStale).toBe(true);
    expect(cachedAfterNewGen.supersededByGeneration).toBe(3);

    // End-to-end API level: cached gen 2 + observed gen 3 NEVER posts /restore_ack!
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
          workspace_generation: 2,
          op_id: 'op-stale-cached-2',
          checkpoint: makeRecord({ id: 'cp-2' }),
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    }));
    const restoreRes = await checkpointsApi.restoreCheckpoint('cp-2', { verifyDisplayedReads: false });
    expect(restoreRes.success).toBe(false);
    expect(restoreRes.stale).toBe(true);
    expect(ackCalls).toHaveLength(0);
  });

  // -------------------------------------------------------------------------
  // H8: Delayed bridge noteRestored preserves recovery retry identity & CAS fields
  // -------------------------------------------------------------------------
  it('H8: delayed bridge noteRestored(null) preserves recovery warning isRecovery/projectId/expectedDigest/expectedUpdatedAt', () => {
    const failedVer = { verified: false, timedOut: true, panels: {} };
    useCheckpointStore.setState({
      projectId: 'proj-rec-h8',
      verificationFailed: true,
      lastVerificationWarning: {
        checkpointName: 'Recovered workspace',
        isRecovery: true,
        projectId: 'proj-rec-h8',
        expectedDigest: 'd'.repeat(64),
        expectedUpdatedAt: '2026-12-22T06:00:00+00:00',
        message: 'Incomplete recovery',
        verification: failedVer,
      },
    });

    // Delayed bridge reconciliation fires noteRestored(null, { verification: failedVer, checkpointName: 'Recovered workspace' })
    useCheckpointStore.getState().noteRestored(null, {
      verification: failedVer,
      checkpointName: 'Recovered workspace',
    });

    const w = useCheckpointStore.getState().lastVerificationWarning;
    expect(w?.isRecovery).toBe(true);
    expect(w?.projectId).toBe('proj-rec-h8');
    expect(w?.expectedDigest).toBe('d'.repeat(64));
    expect(w?.expectedUpdatedAt).toBe('2026-12-22T06:00:00+00:00');
  });

  // -------------------------------------------------------------------------
  // H9: Recovery verification retry enforces safety backup after intervening edits
  // -------------------------------------------------------------------------
  it('H9: restoreRecoveryByProject runs safety checkpoint before retry after local edits and aborts if backup declines', async () => {
    useCheckpointStore.setState({
      projectId: 'proj-h9rec',
      verificationFailed: true,
      dirtySinceCheckpoint: false,
      lastVerificationWarning: {
        checkpointName: 'Recovered workspace',
        isRecovery: true,
        projectId: 'proj-h9rec',
        expectedDigest: 'e'.repeat(64),
        expectedUpdatedAt: '2026-12-22T07:00:00+00:00',
        message: 'Incomplete recovery',
        verification: { verified: false, timedOut: true, panels: {} },
      },
    });
    useCheckpointStore.getState().noteLocalChange();

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValue({
      proceed: false,
      checkpointId: null,
    });
    const restoreRecSpy = vi.spyOn(checkpointsApi, 'restoreRecoverySnapshot');

    const res = await useCheckpointStore.getState().restoreRecoveryByProject('proj-h9rec', {
      expectedDigest: 'e'.repeat(64),
      expectedUpdatedAt: '2026-12-22T07:00:00+00:00',
      skipAutoBackup: true, // Even explicit skipAutoBackup MUST be overridden fail-closed!
    });
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    expect(restoreRecSpy).not.toHaveBeenCalled();
    expect(res).toEqual({ restored: false, verified: false });
  });

  // -------------------------------------------------------------------------
  // R4-3: Background durable recovery saves send CAS preconditions & handle 409 recovery_changed
  // -------------------------------------------------------------------------
  it('R4-3: background recovery bridge sends expectedAbsent then expectedDigest/expectedUpdatedAt and respects 409 recovery_changed', async () => {
    vi.useFakeTimers();
    const listSpy = vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-r4cas',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 1,
      physical_bytes: 0,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      manual_count: 0,
      auto_count: 0,
      recovery: null,
      checkpoints: [],
    });

    const saveCalls: Array<Record<string, unknown>> = [];
    const saveSpy = vi.spyOn(checkpointsApi, 'saveRecoverySnapshot')
      .mockImplementationOnce(async opts => {
        saveCalls.push(opts as Record<string, unknown>);
        return {
          success: true,
          project_id: 'proj-r4cas',
          recovery: {
            project_id: 'proj-r4cas',
            updated_at: '2026-12-22T08:00:00+00:00',
            boot_id: 'boot-1',
            state_ref: '1'.repeat(64),
            content_digest: '2'.repeat(64),
            summary: { dataset_count: 1, panel_count: 1, has_work: true },
          },
        };
      })
      .mockImplementationOnce(async opts => {
        saveCalls.push(opts as Record<string, unknown>);
        const err = Object.assign(new Error('Recovery snapshot changed'), {
          code: 'recovery_changed',
          status: 409,
        });
        throw err;
      });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }

    root = createRoot(container);
    await act(async () => {
      root!.render(<BridgeHost />);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(useCheckpointStore.getState().initialized).toBe(true);

    // 1st edit when recovery is null -> MUST send expectedAbsent: true
    act(() => { useBrowserStore.setState({ start: 47514500 } as never); });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(16_000);
    });
    expect(saveSpy).toHaveBeenCalledTimes(1);
    expect(saveCalls[0]).toMatchObject({ expectedProjectId: 'proj-r4cas', expectedAbsent: true });

    // 2nd edit -> MUST send expectedDigest & expectedUpdatedAt of previous committed recovery!
    listSpy.mockClear();
    act(() => { useBrowserStore.setState({ start: 47514800 } as never); });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(16_000);
    });
    expect(saveSpy).toHaveBeenCalledTimes(2);
    expect(saveCalls[1]).toMatchObject({
      expectedProjectId: 'proj-r4cas',
      expectedDigest: '2'.repeat(64),
      expectedUpdatedAt: '2026-12-22T08:00:00+00:00',
    });
    // On 409 recovery_changed: refreshes store and does NOT schedule blind retry overwrite!
    expect(listSpy).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(65_000);
    });
    expect(saveSpy).toHaveBeenCalledTimes(2);
  });

  // -------------------------------------------------------------------------
  // R4-4: Verification retry is bound to originating projectId (refuses colliding ID in project B)
  // -------------------------------------------------------------------------
  it('R4-4: retrying verification warning from project A after opening project B with colliding ID refuses before backup or restore', async () => {
    useCheckpointStore.setState({
      drawerOpen: true,
      projectId: 'proj-B',
      verificationFailed: true,
      checkpoints: [makeRecord({ id: 'cp-collide', project_id: 'proj-B', name: 'B Colliding' })],
      lastVerificationWarning: {
        checkpointId: 'cp-collide',
        checkpointName: 'A Original',
        projectId: 'proj-A',
        message: 'Verification incomplete for A Original',
        verification: { verified: false, timedOut: true, panels: {} },
      },
    });

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic');
    const restoreSpy = vi.spyOn(checkpointsApi, 'restoreCheckpoint');

    root = createRoot(container);
    await act(async () => {
      root!.render(<CheckpointDrawer />);
    });

    const retryBtn = document.querySelector('[data-testid="checkpoint-verification-retry"]') as HTMLButtonElement | null;
    expect(retryBtn).not.toBeNull();
    await act(async () => {
      retryBtn!.click();
      await new Promise(r => setTimeout(r, 10));
    });

    expect(saveAutoSpy).not.toHaveBeenCalled();
    expect(restoreSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().error?.code).toBe('project_switched');
  });
});
