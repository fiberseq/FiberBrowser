/**
 * Round 16 regression tests covering all frontend Phase 2 findings:
 * - R16-H05: Empty completed cluster refills (workingReadIds: [], total: 0) round-trip cleanly
 * - R16-H06: validateSavedClusterRefill rejects addedAssignments outside workingReadIds
 * - R16-H07: CrashRecoveryBanner refuses missing/mismatched reference_sequence_digest on local FASTA & collections
 * - R16-H08: autoSaveNow marks incompleteRefillPending: true (or throws when required) on refill serializer failure
 * - R16-H10: hydrateCheckpointPayload refuses cross-namespace panel.id/stateKey collisions and swapped scope panel_id
 */
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { DEFAULT_CHECKPOINT_LIMITS, useCheckpointStore } from '../../stores/checkpointStore';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import { resetWorkspaceGenerationForTests, setWorkspaceGeneration } from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { hydrateCheckpointPayload } from './restore';
import * as refillPersistence from './refillPersistence';
import {
  restoreSavedClusterRefills,
  serializeClusterRefills,
} from './refillPersistence';
import { refillRequestKey } from '../clusterRefill/useClusterRefill';
import { autoSaveNow } from '../../hooks/useAutoSave';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import { resetLaunchInfoForTests, resetLaunchOfferForTests } from '../../utils/launchSession';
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
    projectId: 'proj-r16',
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

describe('Checkpoints Phase 2 Round 16 frontend regressions', () => {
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

  it('R16-H05 & R16-H06: empty completed refill round-trips cleanly and outside addedAssignments is rejected', () => {
    const emptyWritten: Record<string, number> = {};
    const fitBase: Record<string, number> = { r1: 0 };
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'DS1', paths: ['/tmp/ds1.bam'], color: '#111', data_type: 'bam' } as never],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, layoutRow: 0, tracks: [] } as never],
      chrom: 'chr19',
      start: 1000,
      end: 5000,
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterPatterns: { 0: [1, 0] },
      clusterCentroids: {},
      clusterPeakRegions: [{ start: 1000, end: 1200, mode: 'accessibility' }],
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
      clusterAssignments: { ds1: fitBase },
      activeReadIds: { ds1: [] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
    } as never);
    const liveQKey = shownQualityKey(useBrowserStore.getState());
    useConfirmedQualityFilters.setState({ revision: 1, key: liveQKey, pending: 0, failed: null });
    const reqKey = refillRequestKey(useBrowserStore.getState(), 'ds1', {});
    expect(reqKey).toBeTruthy();

    useBrowserStore.setState({
      clusterAssignments: { ds1: emptyWritten },
      clusterRefillInfo: {
        ds1: {
          requestKey: reqKey!,
          total: 0,
          counts: {},
          added: 0,
          base: fitBase,
          written: emptyWritten,
          labelSpace: 'fit-1',
          restoredQualityKey: liveQKey,
        },
      },
    } as never);

    const serialized = serializeClusterRefills(useBrowserStore.getState(), {});
    expect(serialized?.ds1).toBeDefined();
    expect(serialized!.ds1.workingReadIds).toEqual([]);
    expect(serialized!.ds1.total).toBe(0);
    expect(serialized!.ds1.added).toBe(0);

    // Restore empty completed cohort against fitBase -> succeeds cleanly!
    const restoreBaseState = { ...useBrowserStore.getState(), clusterAssignments: { ds1: fitBase } };
    const restoredEmpty = restoreSavedClusterRefills(serialized, restoreBaseState as never, {});
    expect(restoredEmpty.restoredKeys).toEqual(['ds1']);
    expect(restoredEmpty.rejectedKeys).toEqual({});
    expect(restoredEmpty.clusterAssignments.ds1).toEqual({});

    // Outside addedAssignments MUST be refused with outside_added_assignment!
    const badOutside = {
      ds1: {
        ...serialized!.ds1,
        workingReadIds: ['r1'],
        addedAssignments: { outside_read: 1 },
        total: 1,
        added: 1,
        counts: { '0': 1, '1': 1 },
      },
    };
    const rejected = restoreSavedClusterRefills(badOutside, restoreBaseState as never, {});
    expect(rejected.restoredKeys).toEqual([]);
    expect(rejected.rejectedKeys.ds1).toBe('outside_added_assignment');
  });

  it('R16-H07: CrashRecoveryBanner refuses missing or mismatched reference_sequence_digest on local FASTA and collections', async () => {
    const scenarios = [
      {
        label: 'local FASTA missing actual digest',
        savedRef: { fastaPath: '/tmp/local_r16.fa', sequenceDigest: 'a'.repeat(64) },
        importResp: {
          success: true,
          workspace_generation: 2,
          has_fasta: true,
          fasta_path: '/tmp/local_r16.fa',
          // reference_sequence_digest intentionally omitted!
          datasets: [],
          frontend: {},
          results: { datasets_loaded: [], datasets_failed: [], tracks_failed: [] },
        },
      },
      {
        label: 'referencePairs collection wrong digest',
        savedRef: {
          referencePairs: [{ fasta: '/tmp/p1.fa', annotation: null }],
          sequenceDigest: 'b'.repeat(64),
        },
        importResp: {
          success: true,
          workspace_generation: 2,
          has_fasta: true,
          reference_sequence_digest: 'c'.repeat(64), // mismatched digest!
          datasets: [],
          frontend: {},
          results: { datasets_loaded: [], datasets_failed: [], tracks_failed: [] },
        },
      },
    ];

    for (const sc of scenarios) {
      resetAllStores();
      setWorkspaceGeneration(1);
      if (root) {
        await act(async () => { root?.unmount(); });
        root = null;
      }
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
          ...(sc.savedRef.fastaPath ? { fastaPath: sc.savedRef.fastaPath, hasFasta: true } : {}),
          ...(sc.savedRef.referencePairs ? { referencePairs: sc.savedRef.referencePairs, hasFasta: true } : {}),
          referenceSequenceDigest: sc.savedRef.sequenceDigest,
        },
      } as never);

      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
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
          return jsonResp(sc.importResp, 200);
        }
        return jsonResp({ ok: true });
      });

      root = createRoot(host!);
      await act(async () => {
        root!.render(<CrashRecoveryBanner onRestored={() => {}} />);
        for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
      });

      let restoreBtn: HTMLButtonElement | undefined;
      await vi.waitFor(() => {
        restoreBtn = Array.from(host!.querySelectorAll('button')).find(b => b.textContent === 'Restore');
        expect(restoreBtn).toBeTruthy();
      }, { timeout: 3000 });
      await act(async () => {
        restoreBtn!.click();
      });
      await vi.waitFor(() => {
        expect(useBrowserStore.getState().error).toMatch(/digest|sequence|reference|mismatch/i);
      }, { timeout: 3000 });
    }
  });

  it('R16-H08: autoSaveNow marks incompleteRefillPending: true (or throws if required) when refill serializer fails', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', path: '/tmp/demo.bam', paths: ['/tmp/demo.bam'] }],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1' }],
      clusterRefill: true,
      clusterAssignments: { ds1: { r1: 0, r2: 1 } },
      clusterFocus: { ds1: [0] },
      clusterPatterns: { 0: [1, 0] },
      clusterPeakRegions: [{ start: 1000, end: 1200 }],
      clusterRefillInfo: {
        ds1: {
          datasetId: 'ds1',
          chrom: 'chr19',
          start: 1000,
          end: 5000,
          added: 1,
          total: 2,
          counts: { 0: 1, 1: 1 },
          written: { r2: 1 },
        },
      },
    } as never);

    vi.spyOn(refillPersistence, 'serializeClusterRefills').mockImplementation(() => {
      throw new Error('injected refill serialization failure');
    });
    const saveSpy = vi.mocked(saveAutoSave);
    saveSpy.mockClear();

    // 1) Best-effort autosave MUST stamp incompleteRefillPending: true (never silently drop refill)!
    await autoSaveNow();
    expect(saveSpy).toHaveBeenCalledTimes(1);
    const savedArg = saveSpy.mock.calls[0][0] as { incompleteRefillPending?: boolean };
    expect(savedArg?.incompleteRefillPending).toBe(true);

    // 2) Required autosave MUST reject with an error!
    await expect(autoSaveNow({ required: true })).rejects.toThrow(/injected refill serialization failure/i);
  });

  it('R16-H10: hydrateCheckpointPayload refuses cross-namespace panel.id/stateKey collisions and swapped scope panel_id', async () => {
    setWorkspaceGeneration(1);
    const basePayload = {
      schema: 'fiberbrowser.checkpoint_payload.v1',
      capture_mode: 'browser',
      workspace_generation: 2,
      session: {
        version: '2.0',
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        datasets: [
          { id: 'd1', label: 'D1', paths: ['/tmp/d1.bam'], color: '#111' },
          { id: 'd2', label: 'D2', paths: ['/tmp/d2.bam'], color: '#222' },
        ],
        frontend: {
          panels: [
            { id: 'd2', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', visible: true },
            { id: 'p2', contentType: 'dataset', datasetId: 'd2', stateKey: 'd2', visible: true },
          ],
        },
      },
      panel_read_scopes: {
        d1: { panel_id: 'd2', state_key: 'd1', dataset_id: 'd1', displayed_ids: ['r0'], total_reads: 1, is_truncated: false },
        d2: { panel_id: 'p2', state_key: 'd2', dataset_id: 'd2', displayed_ids: ['r1'], total_reads: 1, is_truncated: false },
      },
    };

    const resCollision = await hydrateCheckpointPayload(basePayload as never, { verifyDisplayedReads: true });
    expect(resCollision.verification.verified).toBe(false);
    expect((resCollision.verification.malformedFields ?? []).join(' ')).toMatch(/panel_id|collid|ambiguous/i);

    // Swapped embedded panel_id on non-colliding panels MUST also be refused!
    const swappedPayload = {
      ...basePayload,
      session: {
        ...basePayload.session,
        frontend: {
          panels: [
            { id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', visible: true },
            { id: 'p2', contentType: 'dataset', datasetId: 'd2', stateKey: 'd2', visible: true },
          ],
        },
      },
      panel_read_scopes: {
        d1: { panel_id: 'p2', state_key: 'd1', dataset_id: 'd1', displayed_ids: ['r0'], total_reads: 1, is_truncated: false },
        d2: { panel_id: 'p1', state_key: 'd2', dataset_id: 'd2', displayed_ids: ['r1'], total_reads: 1, is_truncated: false },
      },
    };
    const resSwapped = await hydrateCheckpointPayload(swappedPayload as never, { verifyDisplayedReads: true });
    expect(resSwapped.verification.verified).toBe(false);
    expect((resSwapped.verification.malformedFields ?? []).join(' ')).toMatch(/panel_id|conflict/i);
  });
});
