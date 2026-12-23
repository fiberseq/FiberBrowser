/**
 * Round 13 frontend regression tests covering:
 * - R13-H14: Autosave captures workspace identity synchronously with serialized state and discards superseded saves
 * - R13-H17: Malformed jupyterReadFilter / jupyterReadOrder are rejected & surfaced via _malformedFields / _verification
 * - R13-H18: restorePreservedLocalWork preserves sessionStorage backup and returns false on partial refill hydration
 * - R13-M01: Unverified-only work (verificationFailed=true, empty inventory, dirtySinceCheckpoint=false) runs safety backup
 * - R13-M02: Missing projectId is never treated as a verified peer match, and undefined previousBackendVerified is refused
 * - R13-M04: LabSessionShelf flags incomplete_consensus_runs / consensus_runs_failed as unverified error (never clean "Opened")
 * - R13-M06: Real packProfile -> normalizeGallery -> unpackProfile round-trip succeeds, and malformed packed profile is stripped
 * - R13-M09: loadRegistryGenome and clusterAllReads forward protectionToken/projectId/generation headers end-to-end
 */
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  PEER_LOCAL_BACKUP_STORAGE_KEY,
  loadPreservedLocalWorkFromStorage,
} from '../../stores/checkpointStore';
import { useDafcStore } from '../../stores/dafcStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { useGalleryStore, normalizeGallery, packProfile, unpackProfile } from '../plots/gallery';
import { applyImportedState, importSession } from '../../api/session';
import { clusterAllReads } from '../../api/clustering';
import { loadRegistryGenome } from '../../utils/registryGenomeLoad';
import { LabSessionShelf } from '../../components/controls/sidebar/file/LabSessionShelf';
import {
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './restore';
import { resetLaunchInfoForTests } from '../../utils/launchSession';

vi.mock('../../stores/historyStorage', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../stores/historyStorage')>()),
  saveAutoSave: vi.fn(async () => undefined),
  loadAutoSave: vi.fn(async () => null),
}));

import { saveAutoSave } from '../../stores/historyStorage';
import { autoSaveNow } from '../../hooks/useAutoSave';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function resetAllStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  resetLaunchInfoForTests();
  sessionStorage.clear();
  localStorage.clear();
  useBrowserStore.setState({
    datasets: [],
    panels: [],
    chrom: 'chr1',
    start: 1,
    end: 1000,
    hasFasta: false,
    fastaPath: null,
    currentGenome: null,
    modificationOverlays: {},
    orthogonalTracks: [],
    clusterAssignments: {},
    clusterRefillInfo: {},
    savedClusters: [],
    activeReadIds: {},
    readTrackStatus: {},
    selectedPanelIds: new Set(),
    jupyterReadFilter: {},
    jupyterReadOrder: {},
    _historyStack: [],
    _historyPointer: -1,
  } as any);
  useCheckpointStore.setState({
    projectId: null,
    checkpoints: [],
    activeCheckpointId: null,
    previousCheckpointId: null,
    checkpointRevision: 0,
    dirtySinceCheckpoint: false,
    changeCountSinceCheckpoint: 0,
    verificationFailed: false,
    lastVerificationWarning: null,
    externalReplaceNotice: null,
    error: null,
    busy: null,
    busyMessage: null,
    autoPromptHostMounted: false,
    autoFailurePrompt: null,
    initialized: true,
  });
  useDafcStore.setState({ dafcLoaded: false, dafcCoolFile: null, dafcBigbedFile: null, dafcHasBigbed: false } as any);
  useReadActionsStore.getState().reset();
  useConfirmedQualityFilters.setState({
    key: JSON.stringify([{ layer: 'fire', quality_name: 'aq', min_value: 230 }]),
    revision: 1,
    pending: 0,
    failed: null,
  });
  useConfirmedReadSettings.setState({ legacy: null, readEnd: null, revision: 0, pending: 0 });
  useGalleryStore.setState({ version: 2, cap: 50, liveId: null, entries: [], states: {} });
}

describe('Checkpoints Phase 2 Round 13 frontend regressions', () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    resetAllStores();
    vi.mocked(saveAutoSave).mockClear();
    fetchSpy = vi.spyOn(globalThis, 'fetch');
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it('R13-H14: suspended autosave across gen-1 -> gen-2 replacement discards stale save instead of pairing gen-1 data with gen-2 identity', async () => {
    setWorkspaceGeneration(1);
    useCheckpointStore.setState({ projectId: 'proj-A', activeCheckpointId: 'cp-A1' });
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Gen1DS', path: '/g1.bam', paths: ['/g1.bam'] } as any],
      chrom: 'chr1',
      start: 100,
      end: 500,
    } as any);

    let resolveDecl!: (r: Response) => void;
    let markDeclStarted!: () => void;
    const declStarted = new Promise<void>(r => { markDeclStarted = r; });

    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/reference/genome_declarations')) {
        markDeclStarted();
        return new Promise<Response>(res => { resolveDecl = res; });
      }
      if (url.includes('/api/session/launch')) {
        return new Response(JSON.stringify({ boot_id: 'boot-1' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    });

    const savePromise = autoSaveNow();
    await declStarted;

    // Workspace transitions to gen 2 / proj-B / cp-B2 while autosave awaits /api/genome/declarations!
    setWorkspaceGeneration(2);
    useCheckpointStore.setState({ projectId: 'proj-B', activeCheckpointId: 'cp-B2' });
    useBrowserStore.setState({
      datasets: [{ id: 'ds2', label: 'Gen2DS', path: '/g2.bam', paths: ['/g2.bam'] } as any],
    } as any);

    resolveDecl(new Response(JSON.stringify({ declarations: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    await savePromise;

    // Superseded gen-1 autosave MUST be discarded (NEVER saved with proj-B/gen-2 metadata)!
    expect(saveAutoSave).not.toHaveBeenCalled();
  });

  it('R13-H17: malformed jupyterReadFilter / jupyterReadOrder are rejected without installing scalar restrictions', () => {
    const resObj: Record<string, unknown> = {
      datasets: [{ id: 'ds1', label: 'D1', path: '/a.bam', paths: ['/a.bam'] }],
      viewport: { chrom: 'chr1', start: 1, end: 1000 },
      frontend: {
        jupyterReadFilter: { ds1: 42 },
        jupyterReadOrder: 'bad-scalar',
      },
    };
    const applied = applyImportedState(resObj);
    expect(applied.malformedFields).toEqual(expect.arrayContaining(['jupyterReadFilter.ds1', 'jupyterReadOrder']));
    // Scalar 42 MUST NOT be installed into browser store!
    expect(useBrowserStore.getState().jupyterReadFilter).toEqual({});
    expect(useBrowserStore.getState().jupyterReadOrder).toEqual({});
  });

  it('R13-H18: restorePreservedLocalWork preserves sessionStorage backup and returns false when a saved local refill is rejected', async () => {
    setWorkspaceGeneration(2);
    useCheckpointStore.setState({
      projectId: 'proj-peer',
      checkpoints: [{ id: 'cp-safe-1', name: 'Safe1', project_id: 'proj-peer' } as any],
    });
    const snap = {
      generation: 1,
      savedAt: new Date().toISOString(),
      projectId: 'proj-peer',
      previousCheckpointId: 'cp-safe-1',
      previousBackendVerified: true,
      frontendState: {
        chrom: 'chr1',
        start: 1,
        end: 1000,
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1' }],
        savedClusterRefills: {
          missing_panel: { datasetId: 'ds1', workingReadIds: ['r1'], assignments: { r1: 0 } },
        },
      },
    };
    sessionStorage.setItem(PEER_LOCAL_BACKUP_STORAGE_KEY, JSON.stringify(snap));
    useCheckpointStore.setState({
      externalReplaceNotice: {
        checkpointName: 'PeerCP',
        previousCheckpointId: 'cp-safe-1',
        hadLocalChanges: true,
        preservedLocalSnapshot: snap,
      },
    });

    // Stub restoreById to succeed with ds1 loaded on gen 3
    const origRestoreById = useCheckpointStore.getState().restoreById;
    useCheckpointStore.setState({
      restoreById: vi.fn(async () => {
        setWorkspaceGeneration(3);
        useBrowserStore.setState({
          datasets: [{ id: 'ds1', label: 'D1', path: '/a.bam', paths: ['/a.bam'] } as any],
          panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1' } as any],
        } as any);
        return true;
      }) as any,
    });
    try {
      const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
      expect(ok).toBe(false);
      // Local backup in sessionStorage MUST STILL EXIST!
      expect(sessionStorage.getItem(PEER_LOCAL_BACKUP_STORAGE_KEY)).not.toBeNull();
      expect(useCheckpointStore.getState().verificationFailed).toBe(true);
      expect(useCheckpointStore.getState().error?.code).toBe('peer_local_hydration_incomplete');
    } finally {
      useCheckpointStore.setState({ restoreById: origRestoreById });
    }
  });

  it('R13-M01: unverified-only workspace (verificationFailed=true, empty inventory, dirtySinceCheckpoint=false) invokes safety backup in saveAutomatic', async () => {
    setWorkspaceGeneration(1);
    useCheckpointStore.setState({
      projectId: 'proj-unv',
      dirtySinceCheckpoint: false,
      verificationFailed: true,
    });
    let createdCount = 0;
    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/checkpoints') && init?.method === 'POST') {
        createdCount += 1;
        return new Response(
          JSON.stringify({
            success: true,
            checkpoint: { id: 'cp-unv-safe', project_id: 'proj-unv' },
            protection_token: 'prot:unv1',
            workspace_generation: 1,
            checkpoint_revision: 2,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ success: true, checkpoints: [] }), { status: 200 });
    });

    const res = await useCheckpointStore.getState().saveAutomatic({
      name: 'Before replace',
      reason: 'before_restore',
      actionLabel: 'restore',
    });
    expect(res.proceed).toBe(true);
    expect(res.checkpointId).toBe('cp-unv-safe');
    expect(createdCount).toBe(1);
  });

  it('R13-M02: missing project identity cannot certify peer correspondence and legacy undefined previousBackendVerified is refused', async () => {
    // 1) reconcilePreservedSnapshotBackend with previousProjectId=null MUST NOT upgrade to previousBackendVerified=true!
    const snapA = {
      generation: 1,
      savedAt: new Date().toISOString(),
      projectId: 'proj-A',
      previousCheckpointId: null,
      previousBackendVerified: false,
      frontendState: { darkMode: true },
    };
    useCheckpointStore.setState({
      projectId: 'proj-A',
      externalReplaceNotice: {
        checkpointName: 'Peer',
        previousCheckpointId: null,
        hadLocalChanges: true,
        preservedLocalSnapshot: snapA,
      },
    });
    useCheckpointStore.getState().reconcilePreservedSnapshotBackend({
      previousGeneration: 1,
      previousProjectId: null,
      safetyCheckpointId: 'cp-wrong',
    });
    expect(useCheckpointStore.getState().externalReplaceNotice?.preservedLocalSnapshot?.previousBackendVerified).toBe(false);
    expect(useCheckpointStore.getState().externalReplaceNotice?.preservedLocalSnapshot?.previousCheckpointId).toBeNull();

    // 2) Legacy stored snapshot with omitted previousBackendVerified MUST be loaded as false & refused!
    sessionStorage.setItem(PEER_LOCAL_BACKUP_STORAGE_KEY, JSON.stringify({
      generation: 1,
      savedAt: new Date().toISOString(),
      projectId: 'proj-A',
      previousCheckpointId: 'cp-legacy',
      frontendState: { darkMode: true },
    }));
    const loaded = loadPreservedLocalWorkFromStorage();
    expect(loaded?.previousBackendVerified).toBe(false);
    useCheckpointStore.setState({ externalReplaceNotice: null });
    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(false);
    expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
  });

  it('R13-M04: LabSessionShelf flags incomplete_consensus_runs as error & verificationFailed rather than clean Opened', async () => {
    setWorkspaceGeneration(1);
    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/lab/sessions/lab-1')) {
        return new Response(JSON.stringify({ session: { version: '2.0', datasets: [] } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/lab/sessions')) {
        return new Response(JSON.stringify({ sessions: [{ id: 'lab-1', name: 'StaleConsensus', user: 'alice', updated: 1_700_000_000 }] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/session/import') && init?.method === 'POST') {
        return new Response(JSON.stringify({
          success: true,
          workspace_generation: 2,
          incomplete_consensus_runs: true,
          datasets: [],
          overlays: [],
          results: { consensus_runs_failed: ['orig-run: source files changed'] },
          viewport: { chrom: 'chr1', start: 1, end: 1000 },
          frontend: {},
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/tracks')) return new Response(JSON.stringify({ tracks: [] }), { status: 200 });
      return new Response(JSON.stringify({ success: true, checkpoints: [] }), { status: 200 });
    });

    const container = document.createElement('div');
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    const errors: string[] = [];
    try {
      await act(async () => {
        root.render(<LabSessionShelf setError={msg => errors.push(msg)} />);
        for (let i = 0; i < 4; i++) await new Promise(r => setTimeout(r, 0));
      });
      const listBtn = container.querySelector('[data-testid="lab-session-list"]') as HTMLButtonElement | null;
      expect(listBtn).not.toBeNull();
      await act(async () => {
        listBtn!.click();
        for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0));
      });
      const openBtn = [...container.querySelectorAll('button')].find(b => b.textContent?.includes('StaleConsensus'));
      expect(openBtn).toBeDefined();
      await act(async () => {
        openBtn!.click();
        for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0));
      });
      expect(useCheckpointStore.getState().verificationFailed).toBe(true);
      expect(errors.join('\n')).toContain('incomplete reconstruction');
      expect(errors.join('\n')).toContain('orig-run: source files changed');
      expect(container.querySelector('[role="status"]')).toBeNull();
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it('R13-M06: real packProfile -> normalizeGallery -> unpackProfile succeeds and malformed profile is dropped safely', () => {
    const packed = packProfile(20, [
      { id: 'c0', title: 'Cluster 0', raw: { nReads: 12, coverage: [10, 12, 8], signal: [0.2, 0.7, 0.4] } },
    ]);
    const valid = {
      id: 'g-ok',
      name: 'Valid Profile',
      status: 'kept',
      stateId: 's1',
      data: {},
      computedFor: { chrom: 'chr1', start: 0, end: 1000, genome: 'hg38' },
      profile: packed,
    };
    const malformed = {
      id: 'g-bad',
      name: 'Malformed Profile',
      status: 'kept',
      stateId: 's1',
      data: {},
      computedFor: { chrom: 'chr1', start: 0, end: 1000, genome: 'hg38' },
      profile: { binBp: 10, groups: [{}] },
    };
    const g = normalizeGallery({ version: 2, cap: 50, states: { s1: {} }, entries: [valid, malformed] });
    const okEntry = g.entries.find(e => e.id === 'g-ok')!;
    const badEntry = g.entries.find(e => e.id === 'g-bad')!;
    expect(okEntry.profile).toBeDefined();
    const unpacked = unpackProfile(okEntry.profile!);
    expect(unpacked.binBp).toBe(20);
    expect(unpacked.groups[0].raw.nReads).toBe(12);
    expect(Array.from(unpacked.groups[0].raw.coverage)).toEqual([10, 12, 8]);
    // Malformed profile MUST NOT survive normalization to crash unpackProfile()!
    expect(badEntry.profile).toBeUndefined();
  });

  it('R13-M09: loadRegistryGenome and clusterAllReads forward protection token, project ID, and generation headers', async () => {
    setWorkspaceGeneration(4);
    useBrowserStore.setState({ hasFasta: true, currentGenome: 'hg38' } as any);
    useCheckpointStore.setState({ projectId: 'proj-m09', dirtySinceCheckpoint: true });
    const seenHeaders: Array<{ url: string; headers: Record<string, string> }> = [];

    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      const hdrObj: Record<string, string> = {};
      if (init?.headers) {
        new Headers(init.headers).forEach((v, k) => { hdrObj[k.toLowerCase()] = v; });
      }
      seenHeaders.push({ url, headers: hdrObj });
      if (url.includes('/api/checkpoints') && init?.method === 'POST') {
        return new Response(JSON.stringify({
          success: true,
          checkpoint: { id: 'cp-safe-m09', project_id: 'proj-m09' },
          protection_token: 'prot:m09tok1',
          workspace_generation: 4,
          checkpoint_revision: 2,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/load_genome')) {
        return new Response(JSON.stringify({ success: true, genome_id: 'dm6', name: 'dm6', fasta_loaded: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/cluster_all')) {
        return new Response(JSON.stringify({ results: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ success: true, chroms: [], checkpoints: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    await loadRegistryGenome('dm6');
    const genomeCall = seenHeaders.find(c => c.url.includes('/api/load_genome'));
    expect(genomeCall?.headers['x-fiberbrowser-protection-token']).toBe('prot:m09tok1');
    expect(genomeCall?.headers['x-fiberbrowser-project-id']).toBe('proj-m09');
    expect(genomeCall?.headers['x-fiberbrowser-workspace-generation']).toBe('4');

    await clusterAllReads('chr1', 1, 1000, [], 2, false, ['ds1'], 'kmeans', undefined, undefined, 90, 0.5, undefined, undefined, undefined, undefined, {
      protectionToken: 'prot:cl1',
      expectedProjectId: 'proj-m09',
      expectedGeneration: 4,
    });
    const clusterCall = seenHeaders.find(c => c.url.includes('/api/cluster_all'));
    expect(clusterCall?.headers['x-fiberbrowser-protection-token']).toBe('prot:cl1');
    expect(clusterCall?.headers['x-fiberbrowser-project-id']).toBe('proj-m09');
    expect(clusterCall?.headers['x-fiberbrowser-workspace-generation']).toBe('4');
  });
});
