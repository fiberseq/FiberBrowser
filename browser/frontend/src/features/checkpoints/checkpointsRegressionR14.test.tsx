/**
 * Round 14 regression tests covering all frontend Phase 2 findings:
 * - R14-H07: Delayed loadRegistryGenome / useReferenceFastaLoader never mutate a newer generation workspace
 * - R14-H08: IndexedDB recovery refuses 404/405/501 and indeterminate 200 without workspace_generation (zero /api/datasets/add fallback)
 * - R14-H09: Automatic IndexedDB reopen sends require_empty_workspace: true + startup generation
 * - R14-H10: Registry-only IndexedDB recovery refuses missing FASTA sequence reconstruction
 * - R14-H12: restoreSavedClusterRefills rejects missing working-read assignments & count mismatches (never silently shortens)
 * - R14-H13: Partial peer local recovery with unavailable sessionStorage preserves in-memory externalReplaceNotice across REAL restoreById()
 * - R14-M01: Missing peer projectId/generation is never manufactured, reconciled, or restored
 * - R14-M03: Incomplete consensus runs fail shared hydrateCheckpointPayload verification even with zero visible panels
 * - R14-M05: Gallery normalization rejects data[p][g] lacking a valid PackedMatrix
 * - R14-M09: libraryOpen and openFiles forward protection token, project ID, and generation headers on reference loads
 */
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { DEFAULT_CHECKPOINT_LIMITS, useCheckpointStore } from '../../stores/checkpointStore';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import {
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { loadRegistryGenome } from '../../utils/registryGenomeLoad';
import { useReferenceFastaLoader } from '../../hooks/useReferenceFastaLoader';
import { restoreSavedClusterRefills, serializeClusterRefills } from './refillPersistence';
import { refillRequestKey } from '../clusterRefill/useClusterRefill';
import { hydrateCheckpointPayload } from './restore';
import { restoreGallery, galleryForSave } from '../plots/gallery';
import { openLibraryEntries, resetLibraryOpening } from '../../utils/libraryOpen';
import { openLocalPaths } from '../../utils/openFiles';
import { importSession } from '../../api/session';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import {
  launchOfferPending,
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
  setLastSessionPreference,
} from '../../utils/launchSession';
import { loadAutoSave, saveAutoSave } from '../../stores/historyStorage';
import { pickFile } from '../../api/files';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock('../../stores/historyStorage', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../stores/historyStorage')>()),
  loadAutoSave: vi.fn(async () => null),
  clearAutoSave: vi.fn(async () => undefined),
  saveAutoSave: vi.fn(async () => undefined),
  hasRestoredWork: vi.fn(() => false),
}));

vi.mock('../../api/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/files')>()),
  pickFile: vi.fn(async () => ({ success: true, path: '/old/stale.fa' })),
}));

const jsonResp = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function resetAllStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  resetLaunchInfoForTests();
  resetLaunchOfferForTests();
  restoreGallery(undefined);
  localStorage.clear();
  sessionStorage.clear();
  useConfirmedQualityFilters.setState({ revision: 0, key: null, pending: 0, failed: null });
  useBrowserStore.setState({
    datasets: [],
    panels: [],
    chrom: 'chr19',
    start: 1000,
    end: 5000,
    hasFasta: false,
    fastaPath: null,
    currentGenome: null,
    referencePairs: null,
    genomeDeclarations: [],
    selectedPeaks: new Set(),
    clusterAssignments: {},
    clusterFocus: {},
    clusterRefill: false,
    clusterRefillInfo: {},
    clusterPatterns: {},
    clusterCentroids: {},
    clusterPeakRegions: [],
    clusterModelSignature: null,
    clusterModelFitKeys: null,
    clusterModelLabelSpace: null,
    clusterLabelSpace: {},
    clusterFeatureRules: [],
    clusterRefillMaxDistance: 50,
    readTrackStatus: {},
    activeReadIds: {},
    modificationOverlays: {},
    error: null,
    _historyStack: [],
  } as never);
  useCheckpointStore.setState({
    drawerOpen: false,
    createFormOpen: false,
    compareOpen: false,
    settingsOpen: false,
    autoPromptHostMounted: true,
    launchDecisionPending: false,
    serverRecoveryOfferActive: false,
    serverRecoveryStatusUnknown: false,
    projectId: 'proj-r14-a',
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
    comparisonProjectId: null,
    comparing: false,
    autoFailurePrompt: null,
  });
}

describe('Checkpoints Phase 2 Round 14 frontend regressions', () => {
  beforeEach(() => {
    resetAllStores();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('R14-H07: delayed loadRegistryGenome and useReferenceFastaLoader do not overwrite a newer generation workspace', async () => {
    setWorkspaceGeneration(4);
    useBrowserStore.setState({ hasFasta: false, fastaPath: null, currentGenome: null } as never);

    let resolveGenome!: (r: Response) => void;
    vi.stubGlobal('fetch', vi.fn((input: string) => {
      if (String(input).includes('/api/load_genome')) {
        return new Promise<Response>(r => { resolveGenome = r; });
      }
      return Promise.resolve(jsonResp({ success: true }));
    }));

    const pendingLoad = loadRegistryGenome('dm6', { skipAutoBackup: true });
    await new Promise(r => setTimeout(r, 10));

    // Workspace advances to generation 5 with mm39 and /new.fa while dm6 request is in flight!
    setWorkspaceGeneration(5);
    useBrowserStore.setState({ hasFasta: true, fastaPath: '/new.fa', currentGenome: 'mm39' } as never);

    resolveGenome(jsonResp({ success: true, genome_id: 'dm6', name: 'dm6', fasta_loaded: true }));
    const res = await pendingLoad;
    expect(res.success).toBe(false);
    expect(useBrowserStore.getState().currentGenome).toBe('mm39');
    expect(useBrowserStore.getState().fastaPath).toBe('/new.fa');

    // Now test useReferenceFastaLoader: delayed /api/load_fasta must NOT clobber newer gen or call onRemoveGtf!
    const onRemoveGtf = vi.fn();
    let resolveFasta!: (r: Response) => void;
    vi.stubGlobal('fetch', vi.fn((input: string) => {
      if (String(input).includes('/api/load_fasta')) {
        return new Promise<Response>(r => { resolveFasta = r; });
      }
      return Promise.resolve(jsonResp({ success: true }));
    }));
    vi.mocked(pickFile).mockResolvedValueOnce({ success: true, path: '/stale/old.fa' });

    let triggerLoad!: () => Promise<void>;
    function Host() {
      const { handleLoadFasta } = useReferenceFastaLoader({ has_gtf: true, gene_count: 10 }, onRemoveGtf);
      triggerLoad = handleLoadFasta;
      return null;
    }
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    await act(async () => { root.render(<Host />); });

    useBrowserStore.setState({ hasFasta: false, fastaPath: null, currentGenome: null } as never);
    let loadPromise!: Promise<void>;
    await act(async () => {
      loadPromise = triggerLoad();
      await new Promise(r => setTimeout(r, 15));
    });

    // Advance generation to 6 with /fresh.fa while /api/load_fasta is in flight!
    setWorkspaceGeneration(6);
    useBrowserStore.setState({ hasFasta: true, fastaPath: '/fresh.fa', currentGenome: 'hg38' } as never);

    await act(async () => {
      resolveFasta(jsonResp({ success: true, path: '/stale/old.fa', sequences: 1, inferred_genome: 'dm6' }));
      await loadPromise;
    });
    expect(onRemoveGtf).not.toHaveBeenCalled();
    expect(useBrowserStore.getState().fastaPath).toBe('/fresh.fa');
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
    act(() => root.unmount());
    container.remove();
  });

  it('R14-H08 & R14-H09 & R14-H10: IndexedDB recovery refuses 404/indeterminate responses without /api/datasets/add, enforces require_empty_workspace on auto-reopen, and verifies registry FASTA sequence', async () => {
    const savedDs = [
      { id: 'd1', label: 'A', paths: ['/data/a.bam'], color: '#2563eb', data_type: 'bam' },
      { id: 'd2', label: 'B', paths: ['/data/b.bam'], color: '#16a34a', data_type: 'bam' },
    ];
    const baseEntry = {
      state: { datasets: savedDs, chrom: 'chr19', start: 1000, end: 5000, selectedPeaks: [1] },
      timestamp: Date.now() - 10_000,
      bootId: 'before',
    };

    // Case 1 (R14-H08): Indeterminate 200 { success: true } without workspace_generation AND HTTP 404 -> ZERO /api/datasets/add!
    for (const importResp of [() => jsonResp({ success: true }), () => new Response('', { status: 404 })]) {
      resetAllStores();
      vi.mocked(loadAutoSave).mockResolvedValue(baseEntry as never);
      vi.mocked(saveAutoSave).mockClear();
      const calls: string[] = [];
      vi.stubGlobal('fetch', vi.fn(async (input: string) => {
        const url = String(input);
        calls.push(url);
        if (url.includes('/api/session/launch')) {
          return jsonResp({ boot_id: 'now', previous_boot_id: 'before', previous_exit: 'crash' });
        }
        if (url.includes('/api/session/import')) return importResp();
        if (url.includes('/api/datasets')) return jsonResp({ datasets: [] });
        return jsonResp({ success: true });
      }));
      const container = document.createElement('div');
      document.body.appendChild(container);
      const root = createRoot(container);
      await act(async () => {
        root.render(<CrashRecoveryBanner />);
        for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
      });
      const restoreBtn = [...container.querySelectorAll('button')].find(b => b.textContent === 'Restore');
      expect(restoreBtn).toBeDefined();
      await act(async () => {
        restoreBtn!.click();
        for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0));
      });
      expect(calls.some(u => u.includes('/api/session/import'))).toBe(true);
      expect(calls.some(u => u.includes('/api/datasets/add'))).toBe(false);
      expect(useBrowserStore.getState().datasets).toHaveLength(0);
      expect(vi.mocked(saveAutoSave)).not.toHaveBeenCalled();
      expect(launchOfferPending()).toBe(true);
      act(() => root.unmount());
      container.remove();
    }

    // Case 2 (R14-H09): Auto-reopen sends require_empty_workspace: true to /api/session/import!
    resetAllStores();
    setLastSessionPreference('reopen');
    setWorkspaceGeneration(1);
    vi.mocked(loadAutoSave).mockResolvedValue(baseEntry as never);
    let capturedBody: Record<string, unknown> | null = null;
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/session/launch')) {
        return jsonResp({ boot_id: 'now', previous_boot_id: 'before', previous_exit: 'clean' });
      }
      if (url.includes('/api/session/import') && init?.method === 'POST') {
        capturedBody = JSON.parse(String(init.body));
        return jsonResp({ success: false, error: 'workspace_not_empty', message: 'Peer added dataset' }, 409);
      }
      if (url.includes('/api/datasets')) return jsonResp({ datasets: [] });
      return jsonResp({ success: true });
    }));
    const c2 = document.createElement('div');
    document.body.appendChild(c2);
    const r2 = createRoot(c2);
    await act(async () => {
      r2.render(<CrashRecoveryBanner />);
      for (let i = 0; i < 15; i++) await new Promise(r => setTimeout(r, 0));
    });
    expect(capturedBody).not.toBeNull();
    expect(capturedBody!.require_empty_workspace).toBe(true);
    expect(useBrowserStore.getState().datasets).toHaveLength(0);
    act(() => r2.unmount());
    c2.remove();

    // Case 3 (R14-H10): Registry-only IndexedDB snapshot (currentGenome='dm6', fastaPath=null) refuses import lacking FASTA!
    resetAllStores();
    vi.mocked(loadAutoSave).mockResolvedValue({
      state: { datasets: [savedDs[0]], currentGenome: 'dm6', fastaPath: null, chrom: 'chr2L', start: 1000, end: 5000, selectedPeaks: [1] },
      timestamp: Date.now() - 10_000,
      bootId: 'before',
    } as never);
    vi.mocked(saveAutoSave).mockClear();
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes('/api/session/launch')) {
        return jsonResp({ boot_id: 'now', previous_boot_id: 'before', previous_exit: 'crash' });
      }
      if (url.includes('/api/session/import')) {
        return jsonResp({
          success: true,
          workspace_generation: 2,
          datasets: [savedDs[0]],
          overlays: [],
          annotations: [],
          has_fasta: false,
          fasta_loaded: false,
          fasta_path: null,
          current_genome: 'dm6',
          viewport: { chrom: 'chr2L', start: 1000, end: 5000 },
          frontend: {},
          results: {},
        });
      }
      if (url.includes('/api/datasets')) return jsonResp({ datasets: [] });
      return jsonResp({ success: true });
    }));
    const c3 = document.createElement('div');
    document.body.appendChild(c3);
    const r3 = createRoot(c3);
    await act(async () => {
      r3.render(<CrashRecoveryBanner />);
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    const btn3 = [...c3.querySelectorAll('button')].find(b => b.textContent === 'Restore');
    await act(async () => {
      btn3!.click();
      for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0));
    });
    expect(vi.mocked(saveAutoSave)).not.toHaveBeenCalled();
    expect(launchOfferPending()).toBe(true);
    expect(useBrowserStore.getState().error).toContain('dm6');
    act(() => r3.unmount());
    c3.remove();
  });

  it('R14-H12: restoreSavedClusterRefills rejects missing addedAssignments and never silently shortens workingReadIds', () => {
    const baseFit = { r1: 0, r2: 1 };
    const written = { r1: 0, r2: 1, r3: 0, r4: 1 };
    const panel = {
      id: 'ds1',
      contentType: 'dataset',
      datasetId: 'ds1',
      stateKey: 'ds1',
      label: 'Sample 1',
      collapsed: false,
      layoutRow: 0,
      tracks: [],
    };
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
      chrom: 'chr19',
      start: 1000,
      end: 5000,
      panels: [panel],
      clusterRefill: true,
      clusterFocus: { ds1: new Set([0]) },
      clusterAssignments: { ds1: written },
      clusterPatterns: { 0: [1, 0], 1: [0, 1] },
      clusterCentroids: {},
      clusterPeakRegions: [{ start: 1200, end: 1400, mode: 'accessibility' }, { start: 2200, end: 2400, mode: 'accessibility' }],
      clusterModelSignature: 'sig-1',
      clusterModelLabelSpace: 'fit-1',
      clusterModelFitKeys: ['ds1'],
      clusterLabelSpace: { ds1: 'fit-1' },
      clusterRefillMaxDistance: 0.5,
      clusterFeatureRules: [],
      spanningOnly: false,
      dynamicOverlapMode: 'aggressive',
      subnucleosomalThreshold: 90,
      accessibilityThreshold: 0.5,
      analysisSampleSeed: 'seed-1',
      activeReadIds: { ds1: ['r3', 'r1'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
    } as never);

    // Serialize a genuine 4-read refill, then strip addedAssignments for r3 & r4!
    useConfirmedQualityFilters.setState({
      key: shownQualityKey(useBrowserStore.getState()),
      revision: 1,
      pending: 0,
      failed: null,
    });
    const stForSer = useBrowserStore.getState();
    const rk = refillRequestKey(stForSer, 'ds1', {})!;
    useBrowserStore.setState({
      clusterRefillInfo: {
        ds1: {
          requestKey: rk,
          total: 4,
          counts: { '0': 2, '1': 2 },
          added: 2,
          base: baseFit,
          written,
          labelSpace: 'fit-1',
        },
      },
    } as never);
    const serialized = serializeClusterRefills(useBrowserStore.getState(), {});
    expect(serialized?.ds1?.workingReadIds).toHaveLength(4);

    // Tamper: remove addedAssignments so r3 and r4 have no assignment!
    const damaged = {
      ds1: {
        ...serialized!.ds1,
        addedAssignments: {},
      },
    };
    useBrowserStore.setState({
      clusterAssignments: { ds1: { ...baseFit } },
      clusterRefillInfo: {},
    } as never);

    const restored = restoreSavedClusterRefills(damaged, useBrowserStore.getState(), {});
    expect(restored.restoredKeys).toEqual([]);
    expect(restored.rejectedKeys.ds1).toBe('missing_working_read_assignment');
    // Original fit assignments untouched (NEVER shortened/corrupted!).
    expect(restored.clusterAssignments.ds1).toEqual(baseFit);
  });

  it('R14-H13: partial peer local recovery preserves in-memory externalReplaceNotice across REAL restoreById when sessionStorage throws', async () => {
    setWorkspaceGeneration(2);
    // Simulate unavailable browser sessionStorage (QuotaExceededError on setItem/getItem/removeItem).
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    vi.spyOn(Storage.prototype, 'getItem').mockReturnValue(null);

    const preservedSnap = {
      generation: 1,
      savedAt: new Date().toISOString(),
      projectId: 'proj-r14-a',
      previousCheckpointId: 'cp-safety-1',
      previousBackendVerified: true,
      frontendState: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        // Incompatible refill triggers partial local hydration!
        savedClusterRefills: {
          ghostPanel: {
            datasetId: 'ghost',
            chrom: 'chr19',
            start: 1000,
            end: 5000,
            workingReadIds: ['r1'],
            addedAssignments: {},
          },
        },
      },
      storageWarning: 'sessionStorage unavailable',
    };
    useCheckpointStore.setState({
      projectId: 'proj-r14-a',
      checkpoints: [
        {
          id: 'cp-safety-1',
          project_id: 'proj-r14-a',
          name: 'Safety backup',
          kind: 'automatic',
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
          pinned: false,
          logical_bytes: 100,
          stored_bytes: 50,
          summary: { dataset_count: 0, panel_count: 0 },
        },
      ],
      externalReplaceNotice: {
        checkpointName: 'Peer Replace',
        previousCheckpointId: 'cp-safety-1',
        hadLocalChanges: true,
        preservedLocalSnapshot: preservedSnap,
      },
    });

    // Mock backend HTTP endpoints so REAL restoreById() executes end-to-end!
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/checkpoints/cp-safety-1/restore') && init?.method === 'POST') {
        return jsonResp({
          success: true,
          project_id: 'proj-r14-a',
          workspace_generation: 3,
          checkpoint_revision: 2,
          active_checkpoint_id: 'cp-safety-1',
          checkpoint: { id: 'cp-safety-1', name: 'Safety backup', project_id: 'proj-r14-a' },
          datasets: [],
          overlays: [],
          annotations: [],
          has_fasta: false,
          viewport: { chrom: 'chr19', start: 1000, end: 5000 },
          frontend: {},
          panel_read_scopes: {},
        });
      }
      if (url.includes('/api/checkpoints') && (!init?.method || init.method === 'GET')) {
        return jsonResp({
          success: true,
          project_id: 'proj-r14-a',
          active_checkpoint_id: 'cp-safety-1',
          checkpoint_revision: 2,
          physical_bytes: 50,
          limits: DEFAULT_CHECKPOINT_LIMITS,
          checkpoints: [
            {
              id: 'cp-safety-1',
              project_id: 'proj-r14-a',
              name: 'Safety backup',
              kind: 'automatic',
              created_at: new Date().toISOString(),
              updated_at: new Date().toISOString(),
              pinned: false,
              logical_bytes: 100,
              stored_bytes: 50,
              summary: { dataset_count: 0, panel_count: 0 },
            },
          ],
          recovery: null,
        });
      }
      return jsonResp({ success: true });
    }));

    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(false);
    const st = useCheckpointStore.getState();
    expect(st.verificationFailed).toBe(true);
    expect(st.error?.code).toBe('peer_local_hydration_incomplete');
    // Crucial R14-H13 assertion: the ONLY in-memory copy MUST STILL BE PRESENT in externalReplaceNotice!
    expect(st.externalReplaceNotice).not.toBeNull();
    expect(st.externalReplaceNotice?.preservedLocalSnapshot).toEqual(preservedSnap);
  });

  it('R14-M01: missing peer projectId is never manufactured or certified, and null-project snapshot never reaches restoreById', async () => {
    useCheckpointStore.setState({ projectId: 'proj-B' });
    useCheckpointStore.getState().noteExternalReplacement({
      checkpointName: 'Peer B',
      previousCheckpointId: null,
      hadUnsavedLocalEdits: true,
      preservedLocalSnapshot: {
        generation: 4,
        savedAt: new Date().toISOString(),
        projectId: null,
        previousCheckpointId: null,
        previousBackendVerified: false,
        frontendState: { chrom: 'chr1' },
      },
    });
    // projectId MUST stay null (NOT manufactured as 'proj-B'!).
    expect(useCheckpointStore.getState().externalReplaceNotice?.preservedLocalSnapshot?.projectId).toBeNull();

    // Reconciliation with proj-B MUST NOT certify a null-project snapshot!
    useCheckpointStore.getState().reconcilePreservedSnapshotBackend({
      previousGeneration: 4,
      previousProjectId: 'proj-B',
      safetyCheckpointId: 'cp-b-safety',
      checkpointName: 'Peer B',
    });
    expect(useCheckpointStore.getState().externalReplaceNotice?.preservedLocalSnapshot?.previousBackendVerified).toBe(false);

    // Even if a crafted snapshot carries previousBackendVerified: true with projectId: null,
    // restorePreservedLocalWork MUST refuse without calling restoreById()!
    const restoreSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreById');
    useCheckpointStore.setState({
      externalReplaceNotice: {
        checkpointName: 'Crafted',
        previousCheckpointId: 'cp-x',
        hadLocalChanges: true,
        preservedLocalSnapshot: {
          generation: 4,
          savedAt: new Date().toISOString(),
          projectId: null,
          previousCheckpointId: 'cp-x',
          previousBackendVerified: true,
          frontendState: { chrom: 'chr1' },
        },
      },
    });
    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(false);
    expect(restoreSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
  });

  it('R14-M03: incomplete consensus runs fail hydrateCheckpointPayload verification even with zero visible panels and unactivated importSession returns success=false', async () => {
    const out = await hydrateCheckpointPayload({
      success: true,
      workspace_generation: 2,
      datasets: [],
      overlays: [],
      annotations: [],
      has_fasta: false,
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      frontend: {},
      panel_read_scopes: {},
      incomplete_consensus_runs: true,
      results: { consensus_runs_failed: ['run-1: source files changed'] },
      verification_backend: { verified: false, mismatches: ['run-1: source files changed'] },
    });
    expect(out.verification.verified).toBe(false);
    expect(out.verification.incompleteConsensusRuns).toBe(true);
    expect(out.verification.consensusRunsFailed).toEqual(['run-1: source files changed']);

    vi.stubGlobal('fetch', vi.fn(async () => jsonResp({
      success: true,
      activated: false,
      incomplete_consensus_runs: true,
      results: { consensus_runs_failed: ['run-1: source files changed'] },
    })));
    const imp = await importSession({ version: '2.0', datasets: [] });
    expect(imp.success).toBe(false);
    expect((imp as { activated?: boolean }).activated).toBe(false);
  });

  it('R14-M05: restoreGallery drops entries whose data[panel][group] lacks a valid PackedMatrix', () => {
    restoreGallery({
      version: 2,
      cap: 20,
      states: { s1: {} },
      entries: [
        {
          id: 'bad-missing-matrix',
          status: 'kept',
          stateId: 's1',
          computedFor: { chrom: 'chr1', start: 100, end: 500 },
          data: { p: { g: {} } },
        },
      ],
    });
    expect(galleryForSave().entries).toHaveLength(0);
  });

  it('R14-M09: openLibraryPlan and openLocalPaths forward protection token, project ID, and generation headers on reference mutations', async () => {
    setWorkspaceGeneration(3);
    observeWorkspaceGeneration(3);
    useBrowserStore.setState({
      hasFasta: true,
      fastaPath: '/old/hg38.fa',
      currentGenome: 'hg38',
      datasets: [{ id: 'd1', label: 'd1', paths: ['/data/d1.bam'], color: '#2563eb', data_type: 'bam' }],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1' }],
      readTrackStatus: { d1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      activeReadIds: { d1: ['r1'] },
    } as never);
    useConfirmedQualityFilters.setState({
      key: shownQualityKey(useBrowserStore.getState()),
      revision: 1,
      pending: 0,
      failed: null,
    });
    useCheckpointStore.setState({ projectId: 'proj-r14-a', dirtySinceCheckpoint: true, changeCountSinceCheckpoint: 1 });

    const seenHeaders: Array<{ url: string; headers: Headers }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      seenHeaders.push({ url, headers: new Headers(init?.headers) });
      if (url.includes('/api/status')) return jsonResp({ current_genome: 'hg38' });
      if (url.includes('/api/checkpoints') && (!init?.method || init.method === 'GET')) {
        return jsonResp({
          success: true,
          project_id: 'proj-r14-a',
          active_checkpoint_id: null,
          checkpoint_revision: 2,
          physical_bytes: 0,
          limits: DEFAULT_CHECKPOINT_LIMITS,
          checkpoints: [],
          recovery: null,
        });
      }
      if (url.includes('/api/checkpoints') && init?.method === 'POST' && !url.includes('release-protection')) {
        return jsonResp({
          success: true,
          workspace_generation: 3,
          checkpoint_revision: 2,
          protection_token: 'prot:r14m09token1234',
          checkpoint: { id: 'cp-auto-m09', project_id: 'proj-r14-a', name: 'Auto', kind: 'automatic' },
        });
      }
      if (url.includes('/api/load_genome')) {
        return jsonResp({ success: true, genome_id: 'dm6', name: 'dm6', fasta_loaded: true });
      }
      if (url.includes('/api/load_fasta')) {
        return jsonResp({ success: true, path: '/new/ref.fa', sequences: 1, inferred_genome: 'mm39' });
      }
      if (url.includes('/api/datasets')) return jsonResp({ datasets: [] });
      return jsonResp({ success: true });
    }));

    const bamWithGenome = {
      id: 'lib-dm6-1',
      kind: 'bam' as const,
      label: 'fly_bam',
      path: '/data/fly.bam',
      available: true,
      reference: { genome: 'dm6' },
    };
    await openLibraryEntries([bamWithGenome as never], [bamWithGenome as never], ['dm6']);
    const loadGenomeCall = seenHeaders.find(c => c.url.includes('/api/load_genome'));
    expect(loadGenomeCall).toBeDefined();
    expect(loadGenomeCall!.headers.get('X-FiberBrowser-Protection-Token')).toBe('prot:r14m09token1234');
    expect(loadGenomeCall!.headers.get('X-FiberBrowser-Project-Id')).toBe('proj-r14-a');
    expect(loadGenomeCall!.headers.get('X-FiberBrowser-Workspace-Generation')).toBe('3');

    // Also verify openLibraryEntries forwards exact headers on plan.fasta -> /api/load_fasta!
    resetLibraryOpening();
    seenHeaders.length = 0;
    useBrowserStore.setState({
      hasFasta: true,
      fastaPath: '/old/hg38.fa',
      currentGenome: 'hg38',
      datasets: [{ id: 'd1', label: 'd1', paths: ['/data/d1.bam'], color: '#2563eb', data_type: 'bam' }],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1' }],
      readTrackStatus: { d1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      activeReadIds: { d1: ['r1'] },
    } as never);
    const bamWithFasta = {
      id: 'lib-fa-1',
      kind: 'bam' as const,
      label: 'custom_bam',
      path: '/data/custom.bam',
      available: true,
      pipeline: { open_fasta: '/refs/custom.fa' },
    };
    await openLibraryEntries([bamWithFasta as never], [bamWithFasta as never], []);
    const libFastaCall = seenHeaders.find(c => c.url.includes('/api/load_fasta'));
    expect(libFastaCall).toBeDefined();
    expect(libFastaCall!.headers.get('X-FiberBrowser-Protection-Token')).toBe('prot:r14m09token1234');
    expect(libFastaCall!.headers.get('X-FiberBrowser-Project-Id')).toBe('proj-r14-a');
    expect(libFastaCall!.headers.get('X-FiberBrowser-Workspace-Generation')).toBe('3');

    // Now verify openLocalPaths forwards the exact headers on /api/load_fasta too!
    seenHeaders.length = 0;
    useBrowserStore.setState({
      hasFasta: true,
      fastaPath: '/old/hg38.fa',
      currentGenome: 'hg38',
      datasets: [{ id: 'd1', label: 'd1', paths: ['/data/d1.bam'], color: '#2563eb', data_type: 'bam' }],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1' }],
      readTrackStatus: { d1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      activeReadIds: { d1: ['r1'] },
    } as never);
    await openLocalPaths(['/new/ref.fa']);
    const loadFastaCall = seenHeaders.find(c => c.url.includes('/api/load_fasta'));
    expect(loadFastaCall).toBeDefined();
    expect(loadFastaCall!.headers.get('X-FiberBrowser-Protection-Token')).toBe('prot:r14m09token1234');
    expect(loadFastaCall!.headers.get('X-FiberBrowser-Project-Id')).toBe('proj-r14-a');
    expect(loadFastaCall!.headers.get('X-FiberBrowser-Workspace-Generation')).toBe('3');
  });
});
