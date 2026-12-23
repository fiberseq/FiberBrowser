/**
 * Automated regression suite covering ALL frontend findings from Round 10 audit:
 * R10-H04: Peer-local recovery uses snapshot's indivisible backend identity (never mixed across successive notices),
 *          preserves reconstructed backend reference/datasets, and reloads from sessionStorage.
 * R10-H07: Unmounted prompt host on a cold populated workspace NEVER bypasses safety protection (fails closed).
 * R10-H08: Dataset removal guards duplicated-panel stateKey clusterAssignments (not just raw datasetId).
 * R10-H09: Unsettled visible panel (displayed_ids:null) skips durable recovery overwrite (keeps prior good snapshot).
 * R10-H11: Contact-map reload passes requested resolution and verification flags resolution mismatch (verified:false).
 * R10-M05: Empty checkpoint replacement resets savedTracks, captureRegions, savedClusters, and clusterRefill.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useBrowserStore } from '../../stores/browserStore';
import { useDafcStore } from '../../stores/dafcStore';
import { useCheckpointStore, PEER_LOCAL_BACKUP_STORAGE_KEY, loadPreservedLocalWorkFromStorage } from '../../stores/checkpointStore';
import { applyImportedState } from '../../api/session';
import { guardDestructiveActionWithContext, datasetHasDependentWork } from './autoCheckpoint';
import { hydrateCheckpointPayload } from './restore';
import { saveRecoverySnapshot } from '../../api/checkpoints';
import { useDatasetActions } from '../../hooks/useDatasetActions';
import { setWorkspaceGeneration } from './workspaceGeneration';

function makeOkJson(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('Checkpoints Phase 2 Round 10 frontend regressions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    sessionStorage.clear();
    useBrowserStore.setState(useBrowserStore.getInitialState(), true);
    useDafcStore.setState({ dafcLoaded: false, dafcResolutions: [], dafcResolution: 0 } as any);
    useCheckpointStore.setState({
      projectId: null,
      checkpoints: [],
      activeCheckpointId: null,
      previousCheckpointId: null,
      checkpointRevision: 0,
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
      autoFailurePrompt: null,
      autoPromptHostMounted: false,
    });
    setWorkspaceGeneration(1);
  });

  it('R10-H04: successive peer replacements never mix snapshot with wrong backend ID and preserve restored reference/datasets', async () => {
    const restoreByIdSpy = vi.fn().mockImplementation(async (cpId: string) => {
      // Simulate backend restore bringing back hg38 reference + dataset d1!
      useBrowserStore.setState({
        datasets: [{ id: 'd1', label: 'Sample', path: '/a.bam', paths: ['/a.bam'], color: '#000', data_type: 'bam', layer_type: 'all', available_layers: {} } as any],
        hasFasta: true,
        fastaPath: '/ref/hg38.fa',
        currentGenome: 'hg38',
      });
      return cpId === 'cp-one';
    });
    useCheckpointStore.setState({
      projectId: 'proj-p1',
      restoreById: restoreByIdSpy as any,
    });

    // Replacement #1: preserves local edits paired with backend checkpoint 'cp-one'
    useCheckpointStore.getState().noteExternalReplacement({
      checkpointName: 'Peer 1',
      previousCheckpointId: 'cp-one',
      hadUnsavedLocalEdits: true,
      preservedLocalSnapshot: {
        generation: 1,
        savedAt: '2026-12-22T00:00:00Z',
        projectId: 'proj-p1',
        previousCheckpointId: 'cp-one',
        previousBackendVerified: true,
        frontendState: { sessionName: 'My Local Work', chrom: 'chr19', start: 1000, end: 5000 },
      },
    });
    // Replacement #2: newer notice with 'cp-two' and NO new local snapshot MUST NOT rebind snapshot #1 to 'cp-two'!
    useCheckpointStore.getState().noteExternalReplacement({
      checkpointName: 'Peer 2',
      previousCheckpointId: 'cp-two',
      hadUnsavedLocalEdits: false,
      preservedLocalSnapshot: null,
    });

    const ok = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(ok).toBe(true);
    expect(restoreByIdSpy).toHaveBeenCalledWith('cp-one', expect.objectContaining({ expectedProjectId: 'proj-p1' }));
    // Reference & datasets restored from backend MUST NOT be wiped to false/null!
    expect(useBrowserStore.getState().hasFasta).toBe(true);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
    expect(useBrowserStore.getState().datasets).toHaveLength(1);
    expect(useBrowserStore.getState().sessionName).toBe('My Local Work');

    // Reload consumer reads sessionStorage cleanly!
    sessionStorage.setItem(PEER_LOCAL_BACKUP_STORAGE_KEY, JSON.stringify({
      generation: 3,
      savedAt: '2026-12-22T01:00:00Z',
      projectId: 'proj-p1',
      previousCheckpointId: 'cp-one',
      frontendState: { sessionName: 'Reloaded Local' },
    }));
    const loaded = loadPreservedLocalWorkFromStorage();
    expect(loaded?.previousCheckpointId).toBe('cp-one');
    expect(loaded?.projectId).toBe('proj-p1');
  });

  it('R10-H07: cold populated workspace with unmounted prompt host NEVER bypasses safety capture and fails closed', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', path: '/a.bam', paths: ['/a.bam'], color: '#000', data_type: 'bam', layer_type: 'all', available_layers: {} } as any],
      hasFasta: true,
      currentGenome: 'hg38',
    });
    // Store completely uninitialized & prompt host unmounted!
    const saveAutoSpy = vi.fn().mockResolvedValue({ proceed: false, checkpointId: null });
    useCheckpointStore.setState({
      autoPromptHostMounted: false,
      initialized: false,
      dirtySinceCheckpoint: false,
      verificationFailed: false,
      projectId: null,
      checkpoints: [],
      saveAutomatic: saveAutoSpy as any,
    });

    const guard = await guardDestructiveActionWithContext({
      reason: 'before_session_replace',
      name: 'Before replace',
      actionLabel: 'replace session',
    });
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    expect(guard.proceed).toBe(false);
  });

  it('R10-H08: datasetHasDependentWork and handleRemove guard duplicated-panel stateKey clusterAssignments', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', path: '/a.bam', paths: ['/a.bam'], color: '#000', data_type: 'bam', layer_type: 'all', available_layers: {} } as any],
      panels: [
        { id: 'p-copy', contentType: 'dataset', datasetId: 'ds1', stateKey: 'copy', collapsed: false } as any,
      ],
      clusterAssignments: { copy: { r1: 1 } },
    });
    expect(datasetHasDependentWork('ds1', useBrowserStore.getState())).toBe(true);

    const saveAutoSpy = vi.fn().mockResolvedValue({ proceed: false, checkpointId: null });
    useCheckpointStore.setState({ saveAutomatic: saveAutoSpy as any });
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(makeOkJson({ success: true }));

    (globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    let capturedRemove: ((id: string) => Promise<void>) | null = null;
    function Harness() {
      const { handleRemove } = useDatasetActions({ refreshData: vi.fn() });
      capturedRemove = handleRemove;
      return null;
    }
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(React.createElement(Harness));
    });
    await act(async () => {
      await capturedRemove?.('ds1');
    });
    await act(async () => {
      root.unmount();
    });
    container.remove();
    expect(saveAutoSpy).toHaveBeenCalledTimes(1);
    const deleteCalls = fetchSpy.mock.calls.filter(([input]) => String(input).includes('/api/datasets/ds1'));
    expect(deleteCalls).toHaveLength(0);
    expect(useBrowserStore.getState().clusterAssignments.copy).toEqual({ r1: 1 });
  });

  it('R10-H09: saveRecoverySnapshot skips overwrite when a visible dataset panel is unsettled (displayed_ids:null)', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'ds1', label: 'Demo', path: '/a.bam', paths: ['/a.bam'], color: '#000', data_type: 'bam', layer_type: 'all', available_layers: {} } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false } as any],
      activeReadIds: {},
      readTrackStatus: {},
    });
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    const res = await saveRecoverySnapshot();
    expect(res.skipped).toBe(true);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('R10-H11: contact map hydration passes requested resolution and flags resolution mismatch as verified=false', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes('/api/dafc/load')) {
        // Simulate server returning wrong resolution 1000 when 5000 was requested!
        expect(url).toContain('resolution=5000');
        return makeOkJson({ success: true, chroms: [], resolutions: [1000, 5000], current_resolution: 1000, has_bigbed: false });
      }
      if (url.includes('/api/tracks')) {
        return makeOkJson({ tracks: [] });
      }
      return makeOkJson({ success: true });
    });

    const outcome = await hydrateCheckpointPayload({
      success: true,
      workspace_generation: 2,
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      datasets: [],
      overlays: [],
      has_gtf: false,
      has_fasta: false,
      frontend: {},
      contact_map: { cool_file: '/data/sample.mcool', current_resolution: 5000 },
      panel_read_scopes: {},
    }, { verifyDisplayedReads: true });

    expect(fetchSpy).toHaveBeenCalled();
    expect(outcome.verification.verified).toBe(false);
    expect(outcome.verification.contactMapError).toMatch(/5000/);
  });

  it('R10-M05: empty checkpoint replacement resets savedTracks, captureRegions, savedClusters, clusterRefill, and non-preference experiment keys while preserving global preferences', () => {
    const initialRefill = useBrowserStore.getInitialState().clusterRefill;
    useBrowserStore.setState({
      darkMode: true,
      savedTracks: [{ id: 'st1', label: 'Saved Track', path: '/t.bw' } as any],
      captureRegions: [{ id: 'cr1', chrom: 'chr1', start: 10, end: 50, name: 'Cap1' } as any],
      savedClusters: [{ id: 'sc1', name: 'Cluster1' } as any],
      clusterRefill: !initialRefill,
      clusterK: 9,
      analysisSampleSeed: 'custom-seed',
    });
    applyImportedState({ datasets: [], frontend: {}, viewport: {} }, { checkpointMode: true });
    const after = useBrowserStore.getState();
    expect(after.savedTracks).toEqual([]);
    expect(after.captureRegions).toEqual([]);
    expect(after.savedClusters).toEqual([]);
    expect(after.clusterRefill).toBe(initialRefill);
    expect(after.clusterK).toBe(useBrowserStore.getInitialState().clusterK);
    expect(after.analysisSampleSeed).toBe(useBrowserStore.getInitialState().analysisSampleSeed);
    // Intentional global preference preserved when omitted:
    expect(after.darkMode).toBe(true);
  });
});
