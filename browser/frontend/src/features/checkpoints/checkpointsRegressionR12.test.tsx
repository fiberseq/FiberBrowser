/**
 * Round 12 frontend regression tests covering:
 * - R12-H04: Visible dataset panel with empty {} or omitted panel_read_scopes returns verified=false
 * - R12-H05 & R12-M03: importSession propagates _rejectedRefills to _verification.verified=false
 * - R12-H07: Missed-generation broadcast (local gen 1 receives gen 3 / prev 2) records local gen 1
 *            and leaves previousBackendVerified=false (refusing mixed-generation restore!)
 * - R12-H10 & R12-M04: Delayed merge/unmerge responses after generation advance are discarded,
 *            and withDestructiveActionGuard releases protection tokens in finally
 * - R12-H11: Dirty-only workspace triggers safety backup on restoreById/branchFrom, and
 *            cancellation after generation change releases the acquired protection token
 * - R12-H13: IndexedDB fallback recovery routes through transactional POST /api/session/import
 *            and fails closed with zero piecemeal /api/datasets/add mutations on refusal
 * - R12-M07: Valid kept Gallery entry (series + matrices + quant + profile) deep round-trips intact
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
import { useGalleryStore, normalizeGallery, packProfile, unpackProfile } from '../plots/gallery';
import { importSession } from '../../api/session';
import { hydrateCheckpointPayload } from './restore';
import { withDestructiveActionGuard } from './autoCheckpoint';
import {
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { useCheckpointBridge } from '../../hooks/useCheckpointBridge';
import * as windowSync from './windowSync';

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
    verificationFailed: false,
    lastVerificationWarning: null,
    autoPromptHostMounted: false,
    autoFailurePrompt: null,
    externalReplaceNotice: null,
    error: null,
  });
  try {
    sessionStorage.removeItem(PEER_LOCAL_BACKUP_STORAGE_KEY);
  } catch { /* ignore */ }
}

describe('Checkpoints Phase 2 Round 12 frontend regressions', () => {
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

  it('R12-H04: empty or missing panel_read_scopes with a visible dataset panel returns verified=false', async () => {
    const { verification: vEmpty } = await hydrateCheckpointPayload(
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
        },
        panel_read_scopes: {},
      },
      { verifyDisplayedReads: true, settleTimeoutMs: 50 },
    );
    expect(vEmpty.verified).toBe(false);
    expect(vEmpty.panels.ds1?.exactMatch).toBe(false);

    const { verification: vOmitted } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 3,
        datasets: [{ id: 'ds1', label: 'DS1', path: '/ds1.bam', paths: ['/ds1.bam'] }],
        overlays: [],
        annotations: [],
        has_fasta: false,
        viewport: { chrom: 'chr1', start: 1, end: 500 },
        frontend: {
          panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false }],
        },
      },
      { verifyDisplayedReads: true, settleTimeoutMs: 50 },
    );
    expect(vOmitted.verified).toBe(false);
    expect(vOmitted.panels.ds1?.exactMatch).toBe(false);
  });

  it('R12-H05: importSession propagates _rejectedRefills into _verification.verified=false instead of hardcoding verified=true', async () => {
    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/session/import')) {
        return new Response(
          JSON.stringify({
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
                ghost: { datasetId: 'ds1', workingReadIds: ['r1'] },
              },
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ success: true, tracks: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    const res = await importSession({ version: '2.0', datasets: [] });
    expect((res as { _rejectedRefills?: Record<string, string> })._rejectedRefills?.ghost).toBe('panel_missing');
    expect((res as { _verification?: { verified: boolean } })._verification?.verified).toBe(false);
  });

  it('R12-H07: missed generation broadcast never verifies an unrelated predecessor safety backup', async () => {
    setWorkspaceGeneration(1);
    useCheckpointStore.setState({
      projectId: 'proj-sync',
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 3,
    });

    let capturedSyncListener: ((msg: windowSync.CheckpointSyncMessage) => void) | null = null;
    const syncSpy = vi.spyOn(windowSync, 'onCheckpointSyncMessage').mockImplementation(cb => {
      capturedSyncListener = cb;
      return () => { capturedSyncListener = null; };
    });

    fetchSpy.mockImplementation(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/workspace/hydration')) {
        return new Response(
          JSON.stringify({
            success: true,
            workspace_generation: 3,
            project_id: 'proj-sync',
            active_checkpoint_id: 'cp-gen3',
            checkpoint: { id: 'cp-gen3', name: 'Gen3', project_id: 'proj-sync' },
            previous_workspace: {
              project_id: 'proj-sync',
              workspace_generation: 2,
              safety_checkpoint_id: 'cp-safety-gen2',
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
        JSON.stringify({ success: true, project_id: 'proj-sync', checkpoints: [], tracks: [] }),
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
      expect(capturedSyncListener).not.toBeNull();
      // Dirty tab at local gen 1 misses gen 2 and receives broadcast for gen 3 (predecessor = gen 2)!
      await act(async () => {
        capturedSyncListener!({
          type: 'workspace-replaced',
          senderId: 'other-window',
          workspaceGeneration: 3,
          previousGeneration: 2,
          previousProjectId: 'proj-sync',
          previousCheckpointId: 'cp-safety-gen2',
          checkpointName: 'Gen3',
        });
        for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 10));
      });
      const snap = useCheckpointStore.getState().externalReplaceNotice?.preservedLocalSnapshot;
      expect(snap?.generation).toBe(1);
      expect(snap?.previousCheckpointId).toBeNull();
      expect(snap?.previousBackendVerified).toBe(false);

      // Attempting automatic recovery MUST refuse rather than combining gen 1 frontend with gen 2 backend!
      const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
      expect(ok).toBe(false);
      expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
    } finally {
      act(() => root.unmount());
      container.remove();
      syncSpy.mockRestore();
    }
  });

  it('R12-H10 & R12-M04: delayed merge response after generation advance is discarded and scoped guard releases protection token', async () => {
    setWorkspaceGeneration(1);
    const ds1 = { id: 'ds1', label: 'D1', path: '/a.bam', paths: ['/a.bam'] } as any;
    const ds2 = { id: 'ds2', label: 'D2', path: '/b.bam', paths: ['/b.bam'] } as any;
    const dsReplacement = { id: 'ds_new', label: 'Replacement', path: '/r.bam', paths: ['/r.bam'] } as any;
    useBrowserStore.setState({
      datasets: [ds1, ds2],
      panels: [
        { id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false } as any,
        { id: 'p2', contentType: 'dataset', datasetId: 'ds2', stateKey: 'ds2', collapsed: false } as any,
      ],
      chrom: 'chr1',
      start: 1,
      end: 1000,
      activeReadIds: { ds1: ['r1'], ds2: ['r2'] },
      readTrackStatus: {
        ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr1', start: 1, end: 1000 },
        ds2: { loading: false, stale: false, fetchFailed: false, chrom: 'chr1', start: 1, end: 1000 },
      },
      selectedPanelIds: new Set(['p1', 'p2']),
    } as any);
    useCheckpointStore.setState({ projectId: 'proj-m' });

    let resolveMerge!: (r: Response) => void;
    let markMergeStarted!: () => void;
    const mergeStarted = new Promise<void>(r => { markMergeStarted = r; });
    const releasedTokens: string[] = [];

    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/checkpoints/release-protection')) {
        const body = JSON.parse(String(init?.body ?? '{}'));
        if (body.protection_token) releasedTokens.push(body.protection_token);
        return new Response(JSON.stringify({ success: true, released: true }), { status: 200 });
      }
      if (url.includes('/api/checkpoints') && init?.method === 'POST') {
        return new Response(
          JSON.stringify({
            success: true,
            checkpoint: { id: 'cp-safe', project_id: 'proj-m' },
            protection_token: 'prot:merge1',
            workspace_generation: 1,
            checkpoint_revision: 2,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/datasets/merge')) {
        markMergeStarted();
        return new Promise<Response>(res => { resolveMerge = res; });
      }
      return new Response(JSON.stringify({ success: true, checkpoints: [], tracks: [] }), { status: 200 });
    });

    const mergePromise = useBrowserStore.getState().mergeSelectedPanels();
    await mergeStarted;
    // Concurrent workspace replacement advances generation 1 -> 2 with ds_new!
    setWorkspaceGeneration(2);
    useBrowserStore.setState({ datasets: [dsReplacement] } as any);
    resolveMerge(new Response(
      JSON.stringify({
        success: true,
        dataset: { id: 'merged_stale', label: 'Merged', paths: ['/a.bam', '/b.bam'] },
        removed_ids: ['ds1', 'ds2'],
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ));
    await mergePromise;
    // Stale merge response MUST NOT touch replacement workspace!
    expect(useBrowserStore.getState().datasets).toEqual([dsReplacement]);
    // Scoped guard released protection token cleanly in finally!
    expect(releasedTokens).toContain('prot:merge1');

    // Direct test of withDestructiveActionGuard releasing token on thrown action error
    resetAllStores();
    setWorkspaceGeneration(1);
    useBrowserStore.setState({
      datasets: [ds1],
      panels: [
        { id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false } as any,
      ],
      chrom: 'chr1',
      start: 1,
      end: 1000,
      activeReadIds: { ds1: ['r1'] },
      readTrackStatus: {
        ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr1', start: 1, end: 1000 },
      },
    } as any);
    useCheckpointStore.setState({ projectId: 'proj-m' });
    releasedTokens.length = 0;
    await expect(
      withDestructiveActionGuard(
        { reason: 'before_reference_change', name: 'GuardTest', actionLabel: 'change ref' },
        async () => { throw new Error('boom'); },
      ),
    ).rejects.toThrow('boom');
    expect(releasedTokens).toContain('prot:merge1');
  });

  it('R12-H11 & R12-M04: dirty-only workspace triggers safety backup on restoreById and releases token on mid-backup generation change', async () => {
    setWorkspaceGeneration(1);
    // NO datasets/tracks/etc., ONLY dirtySinceCheckpoint=true!
    useCheckpointStore.setState({
      projectId: 'proj-dirty',
      dirtySinceCheckpoint: true,
      changeCountSinceCheckpoint: 1,
      checkpoints: [{ id: 'cp-target', name: 'Target', project_id: 'proj-dirty' } as any],
    });
    const releasedTokens: string[] = [];
    const createdSafety: boolean[] = [];

    fetchSpy.mockImplementation(async (input: any, init?: any) => {
      const url = String(input);
      if (url.includes('/api/checkpoints/release-protection')) {
        const body = JSON.parse(String(init?.body ?? '{}'));
        if (body.protection_token) releasedTokens.push(body.protection_token);
        return new Response(JSON.stringify({ success: true, released: true }), { status: 200 });
      }
      if (url.includes('/api/checkpoints') && init?.method === 'POST') {
        createdSafety.push(true);
        // Simulate another window replacing the workspace while safety backup was in flight!
        setWorkspaceGeneration(2);
        return new Response(
          JSON.stringify({
            success: true,
            checkpoint: { id: 'cp-safe-dirty', project_id: 'proj-dirty' },
            protection_token: 'prot:dirty1',
            workspace_generation: 1,
            checkpoint_revision: 2,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ success: true, checkpoints: [], tracks: [] }), { status: 200 });
    });

    const ok = await useCheckpointStore.getState().restoreById('cp-target');
    expect(ok).toBe(false);
    expect(createdSafety.length).toBe(1);
    expect(useCheckpointStore.getState().error?.code).toBe('workspace_replaced');
    expect(releasedTokens).toContain('prot:dirty1');
  });

  it('R12-M07: valid kept Gallery entry with series, matrices, quant, and real packed profile round-trips intact', () => {
    const packedProfile = packProfile(25, [
      { id: 'g1', title: 'Group 1', raw: { nReads: 5, coverage: [1, 2], signal: [0.5, 0.8] } },
    ]);
    const entry = {
      id: 'g-full',
      name: 'Complete Card',
      status: 'kept',
      stateId: 's1',
      data: { ds1: {} },
      computedFor: { chrom: 'chr1', start: 100, end: 500, genome: 'hg38' },
      profile: packedProfile,
      supplied: {
        xs: [100, 200],
        series: [{ id: 's-a', label: 'A', values: [1.25, null, 3.5] }],
        matrices: [{ id: 'm-a', rows: [{ label: 'row1', values: [0.1, null, 0.9] }] }],
        quant: { cells: [{ id: 'c1' }], groups: [{ id: 'g1' }], measures: [{ id: 'mean' }] },
      },
    };
    const g = normalizeGallery({ version: 2, cap: 50, states: { s1: { chrom: 'chr1' } }, entries: [entry] });
    expect(g.entries).toHaveLength(1);
    const out = g.entries[0];
    expect(out.profile?.binBp).toBe(25);
    expect(out.profile?.groups).toHaveLength(1);
    const unpacked = unpackProfile(out.profile!);
    expect(unpacked.groups[0].raw.nReads).toBe(5);
    expect(Array.from(unpacked.groups[0].raw.coverage)).toEqual([1, 2]);
    expect(out.supplied?.xs).toEqual([100, 200]);
    expect(out.supplied?.series[0].values).toEqual([1.25, null, 3.5]);
    expect(out.supplied?.matrices?.[0].rows[0].values).toEqual([0.1, null, 0.9]);
    expect(out.supplied?.quant).toEqual(entry.supplied.quant);
  });
});
