/**
 * Round 15 regression tests covering all frontend Phase 2 findings:
 * - R15-H05: restore.ts refuses duplicate panel IDs, duplicate effective stateKeys, and dangling fullViewPanelId
 * - R15-H07: CrashRecoveryBanner sends reference.sequence_digest and refuses mismatched reference_sequence_digest
 * - R15-H08: useAutoSave persists savedClusterRefills & incompleteRefillPending; CrashRecoveryBanner refuses incomplete/lost refills
 * - R15-H09: CrashRecoveryBanner refuses unsupported metaLocus state upfront and sends strict_exact_eligibility: true
 * - R15-H10: Delayed showLoadedReference() never mutates a newer generation workspace; same-generation supersession cancels old load
 * - R15-M08: Null/non-positive predecessor generation is rejected across storage load, notice, reconciliation, and restorePreservedLocalWork
 * - R15-M09: Browser transport failures in restoreById, branchFrom, and restoreRecoveryByProject release protection tokens
 */
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import {
  DEFAULT_CHECKPOINT_LIMITS,
  PEER_LOCAL_BACKUP_STORAGE_KEY,
  loadPreservedLocalWorkFromStorage,
  useCheckpointStore,
} from '../../stores/checkpointStore';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import {
  observeWorkspaceGeneration,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { hydrateCheckpointPayload } from './restore';
import { showLoadedReference } from '../../utils/referenceNavigation';
import { loadRegistryGenome } from '../../utils/registryGenomeLoad';
import { noteSequenceDigest, referenceKey } from '../../utils/regionReference';
import { autoSaveNow } from '../../hooks/useAutoSave';
import { refillRequestKey } from '../clusterRefill/useClusterRefill';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import {
  resetLaunchInfoForTests,
  resetLaunchOfferForTests,
} from '../../utils/launchSession';
import { loadAutoSave, saveAutoSave } from '../../stores/historyStorage';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock('../../stores/historyStorage', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../stores/historyStorage')>()),
  loadAutoSave: vi.fn(async () => null),
  clearAutoSave: vi.fn(async () => undefined),
  saveAutoSave: vi.fn(async () => undefined),
  hasRestoredWork: vi.fn(() => false),
}));

const jsonResp = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function resetAllStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  resetLaunchInfoForTests();
  resetLaunchOfferForTests();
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
    projectId: 'proj-r15-a',
    checkpoints: [],
    activeCheckpointId: null,
    previousCheckpointId: null,
    checkpointRevision: 1,
    physicalBytes: 0,
    limits: { ...DEFAULT_CHECKPOINT_LIMITS },
    recovery: null,
    loading: false,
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
    autoFailurePrompt: null,
    initialized: true,
  });
}

describe('Checkpoints Phase 2 Round 15 frontend regressions', () => {
  let root: Root | null = null;
  let host: HTMLDivElement | null = null;

  beforeEach(() => {
    vi.restoreAllMocks();
    resetAllStores();
    host = document.createElement('div');
    document.body.appendChild(host);
  });

  afterEach(async () => {
    if (root) {
      await act(async () => {
        root?.unmount();
      });
      root = null;
    }
    host?.remove();
    host = null;
  });

  it('R15-H05: hydrateCheckpointPayload refuses duplicate panel IDs, duplicate effective stateKeys, and dangling fullViewPanelId', async () => {
    const basePayload = {
      session: {
        version: '2.0',
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        datasets: [
          { id: 'd1', label: 'D1', paths: ['/tmp/d1.bam'], color: '#111' },
          { id: 'd2', label: 'D2', paths: ['/tmp/d2.bam'], color: '#222' },
        ],
        frontend: {
          panels: [
            { id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'k', visible: true },
            { id: 'p2', contentType: 'dataset', datasetId: 'd2', stateKey: 'k', visible: true },
          ],
        },
      },
      capture_mode: 'browser',
      panel_read_scopes: {
        k: { panel_id: 'p1', dataset_id: 'd1', displayed_ids: ['r1'], total_reads: 1, is_truncated: false },
      },
    };

    const resDupKey = await hydrateCheckpointPayload(basePayload as never, { verifyDisplayedReads: true });
    expect(resDupKey.verification.verified).toBe(false);
    expect((resDupKey.verification.malformedFields ?? []).some(m => /duplicate_panel_state_key/i.test(m))).toBe(true);

    const dupIdPayload = structuredClone(basePayload);
    dupIdPayload.session.frontend.panels = [
      { id: 'same-id', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', visible: true },
      { id: 'same-id', contentType: 'dataset', datasetId: 'd2', stateKey: 'd2', visible: true },
    ];
    const resDupId = await hydrateCheckpointPayload(dupIdPayload as never, { verifyDisplayedReads: true });
    expect(resDupId.verification.verified).toBe(false);
    expect((resDupId.verification.malformedFields ?? []).some(m => /duplicate_panel_id/i.test(m))).toBe(true);

    const danglingFvPayload = structuredClone(basePayload);
    danglingFvPayload.session.frontend = {
      panels: [
        { id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', visible: true },
      ],
      fullViewPanelId: 'missing-panel',
    } as never;
    const resDangling = await hydrateCheckpointPayload(danglingFvPayload as never, { verifyDisplayedReads: true });
    expect(resDangling.verification.verified).toBe(false);
    expect((resDangling.verification.malformedFields ?? []).some(m => /dangling_fullViewPanelId/i.test(m))).toBe(true);
  });

  it('R15-H07 & R15-H09: CrashRecoveryBanner sends sequence_digest + strict_exact_eligibility, rejects digest mismatch, and refuses metaLocus upfront', async () => {
    setWorkspaceGeneration(1);
    const savedDigest = 'a'.repeat(64);
    const mismatchDigest = 'b'.repeat(64);
    const capturedBodies: Array<Record<string, unknown>> = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/session/launch')) {
        return jsonResp({ boot_id: 'now', previous_boot_id: 'before', previous_exit: 'crash' });
      }
      if (url.includes('/api/datasets')) {
        return jsonResp({ datasets: [] });
      }
      if (url.includes('/api/status')) {
        return jsonResp({ datasets: 0, has_gtf: false, has_fasta: false, workspace_generation: 1 });
      }
      if (url.includes('/api/session/import')) {
        capturedBodies.push(JSON.parse(String(init?.body || '{}')) as Record<string, unknown>);
        return jsonResp({
          success: true,
          workspace_generation: 2,
          current_genome: 'dm6',
          has_fasta: true,
          reference_sequence_digest: mismatchDigest,
          datasets: [],
          frontend: {},
          results: { datasets_loaded: [], datasets_failed: [], tracks_failed: [] },
        });
      }
      return jsonResp({ ok: true });
    });

    // 1) Unsupported metaLocus state MUST be refused upfront BEFORE calling /api/session/import!
    vi.mocked(loadAutoSave).mockResolvedValueOnce({
      timestamp: Date.now() - 5000,
      bootId: 'before',
      state: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        selectedPeaks: [1],
        datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'] }],
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1' }],
        metaLocus: { active: true, pool_id: 'p-1', status: 'ready' },
      } as never,
    });

    root = createRoot(host!);
    await act(async () => {
      root!.render(<CrashRecoveryBanner onRestored={() => {}} />);
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    const restoreBtn1 = Array.from(host!.querySelectorAll('button')).find(b => b.textContent === 'Restore');
    expect(restoreBtn1).toBeTruthy();
    await act(async () => {
      restoreBtn1!.click();
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    expect(capturedBodies).toHaveLength(0);
    expect(useBrowserStore.getState().error).toMatch(/meta-locus/i);
    expect(useBrowserStore.getState().datasets).toHaveLength(0);

    await act(async () => {
      root!.unmount();
    });
    root = null;
    resetLaunchInfoForTests();
    resetLaunchOfferForTests();

    // 2) Registry recovery with saved referenceSequenceDigest sends sequence_digest + strict_exact_eligibility
    //    and FAILS verification when server returns a mismatched reference_sequence_digest!
    vi.mocked(loadAutoSave).mockResolvedValueOnce({
      timestamp: Date.now() - 5000,
      bootId: 'before',
      state: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        selectedPeaks: [1],
        currentGenome: 'dm6',
        fastaPath: null,
        hasFasta: true,
        referenceSequenceDigest: savedDigest,
        datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'] }],
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1' }],
      } as never,
    });

    root = createRoot(host!);
    await act(async () => {
      root!.render(<CrashRecoveryBanner onRestored={() => {}} />);
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    const restoreBtn2 = Array.from(host!.querySelectorAll('button')).find(b => b.textContent === 'Restore');
    expect(restoreBtn2).toBeTruthy();
    await act(async () => {
      restoreBtn2!.click();
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    expect(capturedBodies).toHaveLength(1);
    expect(capturedBodies[0].strict_exact_eligibility).toBe(true);
    expect(capturedBodies[0].strict_reference_identity).toBe(true);
    expect((capturedBodies[0].session as { reference?: { sequence_digest?: string } }).reference?.sequence_digest).toBe(savedDigest);
    expect(useBrowserStore.getState().error).toMatch(/reference|sequence|dm6/i);
  });

  it('R15-H08: autoSaveNow persists completed savedClusterRefills and CrashRecoveryBanner refuses incomplete or lost refills', async () => {
    setWorkspaceGeneration(1);
    const qKey = shownQualityKey(useBrowserStore.getState());
    useConfirmedQualityFilters.setState({ revision: 1, key: qKey, pending: 0, failed: null });
    noteSequenceDigest(referenceKey('dm6', null), 'c'.repeat(64));

    const writtenMap = { r1: 0, r2: 1 };
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'], color: '#111', data_type: 'bam' } as never],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, layoutRow: 0, tracks: [] } as never],
      currentGenome: 'dm6',
      fastaPath: null,
      hasFasta: true,
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterPatterns: { 0: [1, 0], 1: [0, 1] },
      clusterCentroids: {},
      clusterPeakRegions: [{ start: 1200, end: 1400, mode: 'accessibility' }, { start: 2200, end: 2400, mode: 'accessibility' }],
      clusterModelSignature: 'sig-1',
      clusterModelLabelSpace: 'fit-1',
      clusterModelFitKeys: ['ds1'],
      clusterLabelSpace: { ds1: 'fit-1' },
      clusterFeatureRules: [],
      spanningOnly: false,
      dynamicOverlapMode: 'aggressive',
      subnucleosomalThreshold: 90,
      accessibilityThreshold: 0.5,
      analysisSampleSeed: 'seed-1',
      clusterFocus: { ds1: new Set([0]) },
      clusterAssignments: { ds1: writtenMap },
      activeReadIds: { ds1: ['r1', 'r2'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
    } as never);
    const liveQKey = shownQualityKey(useBrowserStore.getState());
    useConfirmedQualityFilters.setState({ revision: 1, key: liveQKey, pending: 0, failed: null });
    const reqKey = refillRequestKey(useBrowserStore.getState(), 'ds1', {});
    expect(reqKey).toBeTruthy();
    useBrowserStore.setState({
      clusterRefillInfo: {
        ds1: {
          requestKey: reqKey!,
          total: 2,
          counts: { '0': 1, '1': 1 },
          added: 1,
          base: { r1: 0 },
          written: writtenMap,
          labelSpace: 'fit-1',
          restoredQualityKey: liveQKey,
        },
      },
    } as never);

    vi.mocked(saveAutoSave).mockClear();
    await autoSaveNow();
    expect(saveAutoSave).toHaveBeenCalledTimes(1);
    const savedArg = vi.mocked(saveAutoSave).mock.calls[0][0] as Record<string, unknown>;
    expect(savedArg.referenceSequenceDigest).toBe('c'.repeat(64));
    expect(savedArg.savedClusterRefills).toBeTruthy();
    expect((savedArg.savedClusterRefills as Record<string, { addedAssignments?: Record<string, number> }>).ds1?.addedAssignments).toEqual({ r2: 1 });

    // Refusal when incompleteRefillPending is set on the IndexedDB snapshot!
    resetAllStores();
    setWorkspaceGeneration(1);
    const importCalls: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/session/launch')) {
        return jsonResp({ boot_id: 'now', previous_boot_id: 'before', previous_exit: 'crash' });
      }
      if (url.includes('/api/datasets')) return jsonResp({ datasets: [] });
      if (url.includes('/api/session/import')) importCalls.push(url);
      return jsonResp({ ok: true });
    });
    vi.mocked(loadAutoSave).mockResolvedValueOnce({
      timestamp: Date.now() - 5000,
      bootId: 'before',
      state: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        selectedPeaks: [1],
        datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'] }],
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1' }],
        incompleteRefillPending: true,
      } as never,
    });
    root = createRoot(host!);
    await act(async () => {
      root!.render(<CrashRecoveryBanner onRestored={() => {}} />);
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    const restoreBtn = Array.from(host!.querySelectorAll('button')).find(b => b.textContent === 'Restore');
    expect(restoreBtn).toBeTruthy();
    await act(async () => {
      restoreBtn!.click();
      for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    });
    expect(importCalls).toHaveLength(0);
    expect(useBrowserStore.getState().error).toMatch(/refill/i);
    expect(useBrowserStore.getState().datasets).toHaveLength(0);
  });

  it('R15-H10: delayed showLoadedReference() never mutates replacement generation & same-generation supersession discards older load', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    useBrowserStore.setState({ chrom: 'chr19', start: 1000, end: 5000, currentGenome: 'dm6' } as never);

    let resolveChroms!: (r: Response) => void;
    const chromsPromise = new Promise<Response>(r => {
      resolveChroms = r;
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/chroms')) return chromsPromise;
      return jsonResp({ ok: true });
    });

    const navP = showLoadedReference();
    // Workspace replacement advances to generation 2 and sets a new viewport!
    setWorkspaceGeneration(2);
    observeWorkspaceGeneration(2);
    useBrowserStore.setState({ chrom: 'chr2L', start: 100, end: 900, currentGenome: 'hg38' } as never);

    resolveChroms(jsonResp({ chroms: [{ name: 'chrOLD', size: 100000 }] }));
    await navP;

    // Generation-2 viewport MUST remain untouched!
    expect(useBrowserStore.getState().chrom).toBe('chr2L');
    expect(useBrowserStore.getState().start).toBe(100);
    expect(useBrowserStore.getState().end).toBe(900);

    // Same-generation supersession in loadRegistryGenome: load A starts, load B starts & finishes, then A resolves -> B wins!
    let resolveLoadA!: (r: Response) => void;
    const loadAPromise = new Promise<Response>(r => {
      resolveLoadA = r;
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/load_genome?genome_id=mm10')) return loadAPromise;
      if (url.includes('/api/load_genome?genome_id=hg38')) {
        return jsonResp({ success: true, genome_id: 'hg38', name: 'Human hg38', fasta_loaded: true, gtf_loaded: true });
      }
      if (url.includes('/api/status')) {
        return jsonResp({ datasets: 0, has_fasta: true, current_genome: 'hg38', initial_position: { chrom: 'chr1', start: 10, end: 2000 } });
      }
      return jsonResp({ ok: true });
    });

    const pA = loadRegistryGenome('mm10', { skipAutoBackup: true });
    const pB = loadRegistryGenome('hg38', { skipAutoBackup: true });
    const resB = await pB;
    expect(resB.success).toBe(true);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');

    resolveLoadA(jsonResp({ success: true, genome_id: 'mm10', name: 'Mouse mm10', fasta_loaded: true, gtf_loaded: true }));
    const resA = await pA;
    expect(resA.success).toBe(false);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
  });

  it('R15-M08: null or non-positive predecessor generation is rejected across storage deserialization and restorePreservedLocalWork', async () => {
    const restoreSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreById').mockResolvedValue(true);

    // Persisted snapshot with valid projectId + checkpointId + previousBackendVerified=true BUT generation: null!
    sessionStorage.setItem(
      PEER_LOCAL_BACKUP_STORAGE_KEY,
      JSON.stringify({
        generation: null,
        savedAt: new Date().toISOString(),
        frontendState: { chrom: 'chr19', start: 1, end: 200 },
        projectId: 'proj-r15-a',
        previousCheckpointId: 'cp-verified123',
        previousBackendVerified: true,
      }),
    );

    const loaded = loadPreservedLocalWorkFromStorage();
    expect(loaded).not.toBeNull();
    expect(loaded?.generation).toBeNull();
    expect(loaded?.previousBackendVerified).toBe(false);

    // Even if injected directly into store notice with generation: null & previousBackendVerified: true, restorePreservedLocalWork MUST refuse!
    useCheckpointStore.setState({
      externalReplaceNotice: {
        checkpointName: 'Peer',
        previousCheckpointId: 'cp-verified123',
        hadLocalChanges: true,
        preservedLocalSnapshot: {
          generation: null,
          savedAt: new Date().toISOString(),
          frontendState: { chrom: 'chr19', start: 1, end: 200 },
          projectId: 'proj-r15-a',
          previousCheckpointId: 'cp-verified123',
          previousBackendVerified: true,
        },
      },
    });
    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(false);
    expect(restoreSpy).not.toHaveBeenCalled();
    expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
  });

  it('R15-M09: browser transport failures release safety protection tokens in restoreById, branchFrom, and restoreRecoveryByProject', async () => {
    setWorkspaceGeneration(1);
    observeWorkspaceGeneration(1);
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'], color: '#111' } as never],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', visible: true } as never],
    } as never);

    const releasedTokens: Array<{ token: string; projectId: string | null }> = [];
    let tokCounter = 0;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/checkpoints/release-protection')) {
        const body = JSON.parse(String(init?.body || '{}')) as { protection_token: string; project_id?: string | null };
        releasedTokens.push({ token: body.protection_token, projectId: body.project_id ?? null });
        return jsonResp({ released: true });
      }
      if (url.includes('/api/checkpoints/cp-target/restore') || url.includes('/api/checkpoints/cp-target/branch') || url.includes('/api/checkpoints/recovery/restore')) {
        throw new TypeError('Failed to fetch (simulated transport error)');
      }
      return jsonResp({ ok: true });
    });

    const saveAutoSpy = vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockImplementation(async () => {
      tokCounter += 1;
      return {
        proceed: true,
        checkpointId: `cp-auto-${tokCounter}`,
        protectionToken: `prot:tok-${tokCounter}`,
        projectId: 'proj-r15-m09',
        workspaceGeneration: 1,
      };
    });
    useCheckpointStore.setState({
      projectId: 'proj-r15-m09',
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 2,
      checkpoints: [{ id: 'cp-target', name: 'Target', kind: 'manual', created_at: '2026-06-01T00:00:00Z', pinned: false, summary: {} } as never],
    } as never);
    expect(saveAutoSpy).toBeDefined();

    const r1 = await useCheckpointStore.getState().restoreById('cp-target');
    expect(r1).toBe(false);

    const r2 = await useCheckpointStore.getState().branchFrom('cp-target', { name: 'BrFail' });
    expect(r2).toBeNull();

    const r3 = await useCheckpointStore.getState().restoreRecoveryByProject('proj-r15-m09');
    expect(r3.restored).toBe(false);

    // Flush microtasks for void releaseProtectionToken(...)
    await act(async () => {
      await Promise.resolve();
    });

    expect(releasedTokens).toEqual([
      { token: 'prot:tok-1', projectId: 'proj-r15-m09' },
      { token: 'prot:tok-2', projectId: 'proj-r15-m09' },
      { token: 'prot:tok-3', projectId: 'proj-r15-m09' },
    ]);
  });
});
