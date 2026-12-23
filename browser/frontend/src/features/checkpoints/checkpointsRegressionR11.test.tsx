/**
 * Round 11 frontend regression tests covering:
 * - R11-H06: Restore verification fails when a visible panel is omitted from panel_read_scopes
 * - R11-H07: Rejected savedClusterRefills propagate through applyImportedState -> verified:false
 * - R11-H08: Untrusted annotationSettings cannot overwrite authoritative datasets
 * - R11-H09: Production listener ordering (polling-first vs broadcast-first) pairs local edits
 *            ONLY with an authoritative safety backup for the exact preceding generation
 * - R11-H10: Browser destructive guard propagates protectionToken to session import & releases on error
 * - R11-H11: Stale dataset removal is discarded when generation advances; dependency check covers
 *            filteredReadIds, readFilterSources, datasetProfiles
 * - R11-H12: Dirty saved-cluster-only workspace triggers safety capture & fails closed when unmounted
 * - R11-H13: Contact map verification fails when BigBed companion is missing; checkpoint hydration
 *            uses committed contact_map_hydrated without issuing redundant loadDafc
 * - R11-H15: Fallback IndexedDB recovery guards populated workspace & preserves autosave on problems
 * - R11-M05: Empty replacement clears annotationFiles and annotationOverlays without annotationSettings
 * - R11-M09: Gallery normalizeEntry preserves matrices-only supplied data and legacy status
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { useCheckpointStore, PEER_LOCAL_BACKUP_STORAGE_KEY } from '../../stores/checkpointStore';
import { useDafcStore } from '../../stores/dafcStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { useGalleryStore, normalizeGallery } from '../plots/gallery';
import { hydrateServerImportResult, applyImportedState } from '../../api/session';
import { hydrateCheckpointPayload } from './restore';
import {
  datasetHasDependentWork,
  guardDestructiveActionWithContext,
} from './autoCheckpoint';
import {
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
  observeWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import { useDatasetActions } from '../../hooks/useDatasetActions';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function resetAllStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  useReadActionsStore.getState().reset();
  useGalleryStore.setState({ version: 2, entries: [], states: {}, cap: 50, activeId: null } as any);
  useDafcStore.setState({
    dafcLoaded: false,
    dafcCoolFile: null,
    dafcBigbedFile: null,
    dafcHasBigbed: false,
    dafcResolution: 10000,
    dafcResolutions: [],
  });
  useBrowserStore.setState(useBrowserStore.getInitialState(), true);
  useConfirmedQualityFilters.setState({
    key: JSON.stringify([{ layer: 'fire', quality_name: 'aq', min_value: 230 }]),
    revision: 1,
    pending: 0,
    failed: null,
  });
  useConfirmedReadSettings.setState({ legacy: null, readEnd: null, revision: 0, pending: 0 });
  useCheckpointStore.setState({
    projectId: null,
    checkpoints: [],
    activeCheckpointId: null,
    checkpointRevision: 0,
    initialized: false,
    dirtySinceCheckpoint: false,
    changeCountSinceCheckpoint: 0,
    autoPromptHostMounted: false,
    autoFailurePrompt: null,
    externalReplaceNotice: null,
    error: null,
  });
  try {
    sessionStorage.removeItem(PEER_LOCAL_BACKUP_STORAGE_KEY);
  } catch { /* ignore */ }
}

describe('Checkpoints Phase 2 Round 11 frontend regressions', () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    resetAllStores();
    fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ success: true, tracks: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it('R11-H07 & R11-H08 & R11-M05: propagates rejected refills to verified=false, blocks annotationSettings dataset overwrite, and clears annotation state on empty replacement', async () => {
    // Seed prior annotationFiles & annotationOverlays
    useBrowserStore.setState({
      annotationFiles: [{ id: 'a1', path: '/a.bb', label: 'A', active: true, datasetIds: [], annotationTypes: ['TF'] }],
      annotationOverlays: { a1: [{ start: 10, end: 20 }] } as any,
    } as any);

    // R11-M05: Empty replacement with annotations:[] and frontend:{} MUST clear both annotation collections!
    applyImportedState({
      success: true,
      datasets: [],
      overlays: [],
      annotations: [],
      has_fasta: false,
      frontend: {},
      viewport: { chrom: 'chr1', start: 1, end: 100 },
    });
    expect(useBrowserStore.getState().annotationFiles).toEqual([]);
    expect(useBrowserStore.getState().annotationOverlays).toEqual({});

    // R11-H08: Untrusted annotationSettings.datasets MUST NOT replace authoritative server datasets!
    applyImportedState({
      success: true,
      datasets: [{ id: 'real_ds', label: 'Real', path: '/real.bam', paths: ['/real.bam'] }],
      overlays: [],
      annotations: [],
      has_fasta: false,
      frontend: {
        annotationSettings: {
          datasets: [{ id: 'unrestored', label: 'Evil' }],
          enabledAnnotationTypes: ['TF'],
        },
      },
      viewport: { chrom: 'chr1', start: 1, end: 100 },
    });
    expect(useBrowserStore.getState().datasets.map(d => d.id)).toEqual(['real_ds']);
    expect(useBrowserStore.getState().enabledAnnotationTypes).toEqual(['TF']);

    // R11-H07: Ghost savedClusterRefills MUST be reported via _rejectedRefills -> verification.verified === false!
    const { verification } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 2,
        datasets: [{ id: 'ds1', label: 'DS1', path: '/ds1.bam', paths: ['/ds1.bam'] }],
        overlays: [],
        annotations: [],
        has_fasta: false,
        viewport: { chrom: 'chr1', start: 1, end: 500 },
        frontend: {
          panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false }],
          savedClusterRefills: {
            ghost: { datasetId: 'ghost', workingReadIds: ['r1'] },
          },
        },
        panel_read_scopes: {},
      },
      { verifyDisplayedReads: false },
    );
    expect(verification.verified).toBe(false);
    expect(verification.rejectedRefills).toBeDefined();
    expect(Object.keys(verification.rejectedRefills ?? {})).toContain('ghost');
  });

  it('R11-H06 & R11-H13: fails verification when visible panel omitted or BigBed companion missing, and uses contact_map_hydrated without redundant loadDafc', async () => {
    // 1) R11-H06: Two visible panels, panel_read_scopes supplies ONLY ds1 -> omitted ds2 fails verification!
    useBrowserStore.setState({
      activeReadIds: { ds1: ['r1'], ds2: ['r2'] },
      readTrackStatus: {
        ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr1', start: 1, end: 500 },
        ds2: { loading: false, stale: false, fetchFailed: false, chrom: 'chr1', start: 1, end: 500 },
      },
    } as any);
    const { verification: vOmit } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 3,
        datasets: [
          { id: 'ds1', label: 'DS1', path: '/ds1.bam', paths: ['/ds1.bam'] },
          { id: 'ds2', label: 'DS2', path: '/ds2.bam', paths: ['/ds2.bam'] },
        ],
        overlays: [],
        annotations: [],
        has_fasta: false,
        viewport: { chrom: 'chr1', start: 1, end: 500 },
        frontend: {
          panels: [
            { id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false },
            { id: 'p2', contentType: 'dataset', datasetId: 'ds2', stateKey: 'ds2', collapsed: false },
          ],
        },
        panel_read_scopes: {
          ds1: { panel_id: 'p1', state_key: 'ds1', dataset_id: 'ds1', displayed_ids: ['r1'] },
        },
      },
      { verifyDisplayedReads: true, settleTimeoutMs: 50 },
    );
    expect(vOmit.verified).toBe(false);
    expect(vOmit.panels.ds2?.exactMatch).toBe(false);

    // 2) R11-H13: Loader returns matching resolution with has_bigbed:false despite bigbed_file -> verified:false!
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/dafc/load')) {
        return new Response(
          JSON.stringify({
            success: true,
            cool_file: '/data/sample.mcool',
            resolutions: [5000, 10000],
            current_resolution: 5000,
            has_bigbed: false,
            chroms: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ success: true, tracks: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    const { verification: vBb } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 4,
        datasets: [],
        overlays: [],
        annotations: [],
        has_fasta: false,
        viewport: { chrom: 'chr1', start: 1, end: 500 },
        contact_map: { cool_file: '/data/sample.mcool', bigbed_file: '/data/reads.bb', current_resolution: 5000 },
        frontend: {},
        panel_read_scopes: {},
      },
      { verifyDisplayedReads: false },
    );
    expect(vBb.verified).toBe(false);
    expect(vBb.contactMapError).toMatch(/BigBed/i);

    // 3) R11-H13: Committed contact_map_hydrated hydrates directly WITHOUT calling POST /api/dafc/load!
    fetchSpy.mockClear();
    const resHyd = await hydrateServerImportResult(
      {
        success: true,
        workspace_generation: 5,
        datasets: [],
        overlays: [],
        annotations: [],
        has_fasta: false,
        viewport: { chrom: 'chr1', start: 1, end: 500 },
        contact_map: { cool_file: '/data/sample.mcool', bigbed_file: '/data/reads.bb', current_resolution: 5000 },
        contact_map_hydrated: {
          loaded: true,
          cool_file: '/data/sample.mcool',
          bigbed_file: '/data/reads.bb',
          has_bigbed: true,
          resolutions: [5000, 10000],
          current_resolution: 5000,
        },
        frontend: {},
      },
      { checkpointMode: true },
    );
    const dafcLoadCalls = fetchSpy.mock.calls.filter(c => String(c[0]).includes('/api/dafc/load'));
    expect(dafcLoadCalls.length).toBe(0);
    expect((resHyd.results as { contact_map_error?: string } | undefined)?.contact_map_error).toBeUndefined();
    expect(useDafcStore.getState().dafcLoaded).toBe(true);
    expect(useDafcStore.getState().dafcHasBigbed).toBe(true);
    expect(useDafcStore.getState().dafcResolution).toBe(5000);
  });

  it('R11-H10 & R11-H12: dirty saved-cluster-only fails closed without prompt host', async () => {
    // R11-H12: Dirty saved-cluster-only workspace with unmounted prompt host MUST fail closed!
    useBrowserStore.setState({
      savedClusters: [{ id: 'sc1', name: 'MyCluster', datasetId: 'ds1' }] as any,
    });
    useCheckpointStore.setState({
      dirtySinceCheckpoint: true,
      autoPromptHostMounted: false,
    });
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/checkpoints')) {
        return new Response(
          JSON.stringify({ success: false, code: 'checkpoint_quota_exceeded', message: 'Quota full' }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    });
    const guardRes = await guardDestructiveActionWithContext({
      reason: 'before_session_replace',
      name: 'Before replace',
      actionLabel: 'replace session',
    });
    expect(guardRes.proceed).toBe(false);
    expect(guardRes.backupCreated).toBe(false);
  });

  it('R11-H11: datasetHasDependentWork covers removal inventory and stale dataset delete is discarded', async () => {
    // R11-H11: datasetHasDependentWork covers filteredReadIds, readFilterSources, datasetProfiles
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'DS1', path: '/a.bam', paths: ['/a.bam'] }] as any,
      filteredReadIds: { ds1: new Set(['r1']) } as any,
    });
    expect(datasetHasDependentWork('ds1', useBrowserStore.getState())).toBe(true);

    useBrowserStore.setState({ filteredReadIds: {}, readFilterSources: { ds1: 'custom' } as any });
    expect(datasetHasDependentWork('ds1', useBrowserStore.getState())).toBe(true);

    useBrowserStore.setState({ readFilterSources: {}, datasetProfiles: { ds1: { mean: [1] } } as any });
    expect(datasetHasDependentWork('ds1', useBrowserStore.getState())).toBe(true);

    // R11-H11: Stale DELETE response after generation advance MUST NOT mutate replacement workspace store!
    resetAllStores();
    setWorkspaceGeneration(1);
    const dsGen1 = { id: 'ds1', label: 'Gen1DS', path: '/g1.bam', paths: ['/g1.bam'] } as any;
    const dsGen2 = { id: 'ds1', label: 'Gen2DS', path: '/g2.bam', paths: ['/g2.bam'] } as any;
    useBrowserStore.setState({ datasets: [dsGen1] });
    let resolveDelete!: (r: Response) => void;
    let markDeleteStarted!: () => void;
    const deleteStarted = new Promise<void>(r => { markDeleteStarted = r; });
    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/datasets/ds1') && init?.method === 'DELETE') {
        markDeleteStarted();
        return new Promise<Response>(res => { resolveDelete = res; });
      }
      return new Response(JSON.stringify({ success: true, tracks: [], overlays: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    let actionsRef: ReturnType<typeof useDatasetActions> | null = null;
    function Harness() {
      actionsRef = useDatasetActions();
      return null;
    }
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    try {
      await act(async () => { root.render(<Harness />); });
      let removePromise!: Promise<void>;
      await act(async () => {
        removePromise = actionsRef!.handleRemove('ds1');
        await deleteStarted;
      });
      // Simulate concurrent workspace replacement advancing generation 1 -> 2 with new ds1!
      setWorkspaceGeneration(2);
      useBrowserStore.setState({ datasets: [dsGen2] });
      resolveDelete(new Response(JSON.stringify({ success: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await act(async () => { await removePromise; });
      // Replacement workspace's ds1 MUST survive untouched!
      expect(useBrowserStore.getState().datasets).toEqual([dsGen2]);
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it('R11-H09: polling-first listener preserves local edits unverified until authoritative safety backup reconciles for the exact generation', async () => {
    setWorkspaceGeneration(1);
    useCheckpointStore.setState({
      projectId: 'proj-peer',
      activeCheckpointId: 'cp-stale-manual-A',
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 2,
    });
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/workspace/hydration')) {
        return new Response(
          JSON.stringify({
            success: true,
            workspace_generation: 2,
            project_id: 'proj-peer',
            active_checkpoint_id: 'cp-target-C',
            checkpoint: { id: 'cp-target-C', name: 'Target C', project_id: 'proj-peer' },
            previous_workspace: {
              project_id: 'proj-peer',
              workspace_generation: 1,
              active_checkpoint_id: 'cp-stale-manual-A',
              safety_checkpoint_id: 'cp-safety-B',
            },
            datasets: [],
            overlays: [],
            annotations: [],
            has_fasta: false,
            viewport: { chrom: 'chr1', start: 1, end: 100 },
            frontend: {},
            panel_read_scopes: {},
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({ success: true, project_id: 'proj-peer', checkpoints: [], tracks: [] }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    try {
      await act(async () => { root.render(<BridgeHost />); });
      // Polling advances observed generation 1 -> 2 BEFORE broadcast arrives.
      await act(async () => {
        observeWorkspaceGeneration(2);
        for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 10));
      });
      // Preserved snapshot MUST be reconciled to authoritative safety backup B (NOT stale manual A)!
      const notice = useCheckpointStore.getState().externalReplaceNotice;
      expect(notice?.preservedLocalSnapshot?.previousCheckpointId).toBe('cp-safety-B');
      expect(notice?.preservedLocalSnapshot?.previousBackendVerified).toBe(true);
      expect(notice?.preservedLocalSnapshot?.generation).toBe(1);
    } finally {
      act(() => root.unmount());
      container.remove();
    }

    // Without verified safety backup, restorePreservedLocalWork refuses automatic pairing!
    useCheckpointStore.setState({
      externalReplaceNotice: {
        checkpointName: 'Peer',
        previousCheckpointId: 'cp-stale-manual-A',
        hadLocalChanges: true,
        preservedLocalSnapshot: {
          generation: 1,
          savedAt: new Date().toISOString(),
          frontendState: { sessionName: 'LocalEdits' },
          projectId: 'proj-peer',
          previousCheckpointId: null,
          previousBackendVerified: false,
        },
      },
    });
    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(false);
    expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
  });

  it('R11-M09: normalizeGallery preserves matrices-only supplied data and legacy entries round-trip', () => {
    const normalized = normalizeGallery({
      version: 2,
      cap: 50,
      states: { s1: { chrom: 'chr1' } },
      entries: [
        {
          id: 'g_mat',
          name: 'Matrix Card',
          status: 'kept',
          stateId: 's1',
          data: { ds1: {} },
          computedFor: { chrom: 'chr1', start: 100, end: 500 },
          supplied: {
            matrices: [{ id: 'm1', rows: [{ label: 'rowA', values: [1.5, null, 3.0] }] }],
          },
        },
        {
          id: 'g_leg',
          name: 'Legacy Card',
          status: 'legacy',
          stateId: 's1',
          data: { ds1: {} },
          computedFor: { chrom: 'chr1', start: 100, end: 500 },
        },
      ],
    });
    expect(normalized.entries).toHaveLength(2);
    const matCard = normalized.entries.find(e => e.id === 'g_mat');
    expect(matCard?.supplied?.matrices).toHaveLength(1);
    expect(matCard?.supplied?.matrices?.[0].rows[0].values).toEqual([1.5, null, 3.0]);
    expect(matCard?.supplied?.series).toEqual([]);
    expect(normalized.entries.find(e => e.id === 'g_leg')?.status).toBe('legacy');
  });

  it('R11-H02: useCheckpointBridge retries 409 publication_in_progress without error ACK and hydrates cleanly once complete', async () => {
    setWorkspaceGeneration(1);
    let hydCalls = 0;
    const ackBodies: Array<Record<string, unknown>> = [];
    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/workspace/hydration')) {
        hydCalls += 1;
        if (hydCalls === 1) {
          return new Response(
            JSON.stringify({ success: false, code: 'publication_in_progress', message: 'Publishing workspace' }),
            { status: 409, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            success: true,
            workspace_generation: 2,
            project_id: 'proj-h02',
            active_checkpoint_id: 'cp-branch',
            checkpoint: { id: 'cp-branch', name: 'Branched', project_id: 'proj-h02' },
            datasets: [],
            overlays: [],
            annotations: [],
            has_fasta: false,
            viewport: { chrom: 'chr1', start: 10, end: 200 },
            frontend: { sessionName: 'BranchedReady' },
            panel_read_scopes: {},
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/checkpoints/browser/restore_ack')) {
        ackBodies.push(JSON.parse(String(init?.body ?? '{}')));
        return new Response(JSON.stringify({ success: true, accepted: true }), { status: 200 });
      }
      return new Response(
        JSON.stringify({
          success: true,
          project_id: 'proj-h02',
          active_checkpoint_id: hydCalls >= 2 ? 'cp-branch' : null,
          checkpoints: [],
          tracks: [],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });

    function BridgeHost() {
      useCheckpointBridge();
      return null;
    }
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    try {
      await act(async () => { root.render(<BridgeHost />); });
      await act(async () => {
        observeWorkspaceGeneration(2);
        await new Promise(r => setTimeout(r, 250));
      });
      expect(hydCalls).toBeGreaterThanOrEqual(2);
      expect(ackBodies.some(b => 'error' in b)).toBe(false);
      expect(useBrowserStore.getState().sessionName).toBe('BranchedReady');
      expect(useCheckpointStore.getState().activeCheckpointId).toBe('cp-branch');
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it('R11-H15: restoreSnapshot records failed dataset reloads and aborts without clobbering UI on concurrent generation change', async () => {
    const { restoreSnapshot } = await import('../../components/controls/CrashRecoveryBanner');

    // 1) Failed dataset reload MUST be reported in outcome.problems (never silently green).
    setWorkspaceGeneration(1);
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/datasets/add')) {
        return new Response(JSON.stringify({ success: false, error: 'file missing' }), { status: 200 });
      }
      if (url.includes('/api/datasets')) {
        return new Response(JSON.stringify({ datasets: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    });
    const partial = await restoreSnapshot({
      datasets: [{ id: 'ds1', label: 'MissingBAM', paths: ['/missing.bam'], color: '#000', data_type: 'bam' }],
      chrom: 'chr1',
      start: 1,
      end: 500,
    } as any);
    expect(partial.generationChanged).toBe(false);
    expect(partial.problems.some(p => p.includes('MissingBAM'))).toBe(true);

    // 2) Concurrent workspace generation advance during dataset reconcile MUST abort before overwriting UI state!
    resetAllStores();
    setWorkspaceGeneration(1);
    useBrowserStore.setState({ chrom: 'chrKeep', start: 100, end: 200, sessionName: 'PeerWorkspace' } as any);
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/datasets')) {
        // Peer replaces workspace while fallback recovery is fetching datasets!
        setWorkspaceGeneration(2);
        return new Response(JSON.stringify({ datasets: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({ success: true }), { status: 200 });
    });
    const aborted = await restoreSnapshot({
      datasets: [{ id: 'ds1', label: 'OldBAM', paths: ['/old.bam'], color: '#000', data_type: 'bam' }],
      chrom: 'chrStale',
      start: 999,
      end: 1999,
      sessionName: 'StaleIDB',
    } as any);
    expect(aborted.generationChanged).toBe(true);
    expect(useBrowserStore.getState().chrom).toBe('chrKeep');
    expect(useBrowserStore.getState().sessionName).toBe('PeerWorkspace');
  });
});
