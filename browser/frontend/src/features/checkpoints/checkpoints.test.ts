import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useRegionCatalogStore } from '../../stores/regionCatalogStore';
import { useTrackFeedStore } from '../../stores/trackFeedStore';
import { beginActivity } from '../../stores/activityStore';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import { applyImportedState, collectFrontendState } from '../../api/session';
import { refillIsCurrent } from '../clusterRefill/clusterRefill';
import { refillJobs, refillRequestKey, restoreRefilledPanels } from '../clusterRefill/useClusterRefill';
import { useWorkspaceStore } from '../plots/workspace';
import { collectCheckpointState, collectPanelReadScopes } from './capture';
import { restoreSavedClusterRefills, serializeClusterRefills } from './refillPersistence';
import { hydrateCheckpointPayload, verifyDisplayedReadScopes } from './restore';
import {
  adoptInitialWorkspaceGeneration,
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  isRestoringCheckpoint,
  observeWorkspaceGeneration,
  onWorkspaceGenerationAdvance,
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { adoptRestoredReadSettings, settingsWrite } from '../../hooks/readSettingsJoin';

function seedClusteredRefillStore() {
  const baseFit = { r1: 0, r2: 1 };
  const writtenRefill = { r1: 0, r2: 1, r3: 0, r4: 1 };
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
    datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' } as any],
    panels: [panel as any],
    chrom: 'chr19',
    start: 1000,
    end: 5000,
    clusterRefill: true,
    clusterRefillMaxDistance: 0.5,
    clusterPatterns: { 0: [1, 0], 1: [0, 1] },
    clusterCentroids: {},
    clusterPeakRegions: [{ start: 1200, end: 1400, mode: 'accessibility' }, { start: 2200, end: 2400, mode: 'accessibility' }],
    clusterModelSignature: 'sig-1',
    clusterModelLabelSpace: 'fit-1',
    clusterModelFitKeys: ['ds1'],
    clusterLabelSpace: { ds1: 'fit-1' },
    clusterFocus: { ds1: new Set([0]) },
    clusterAssignments: { ds1: writtenRefill },
    clusterFeatureRules: [],
    spanningOnly: false,
    dynamicOverlapMode: 'aggressive',
    subnucleosomalThreshold: 90,
    accessibilityThreshold: 0.5,
    analysisSampleSeed: 'seed-1',
    activeReadIds: { ds1: ['r3', 'r1'] },
    readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
    filteredReadIds: {},
    selectedDatasets: new Set(['ds1']),
    darkMode: false,
    uiScale: 1,
    _historyStack: [],
    _historyPointer: -1,
    _lastRestoreTime: 0,
  } as any);
  const s = useBrowserStore.getState();
  const reqKey = refillRequestKey(s, 'ds1')!;
  useBrowserStore.setState({
    clusterRefillInfo: {
      ds1: {
        requestKey: reqKey,
        total: 4,
        counts: { '0': 2, '1': 2 },
        added: 2,
        base: baseFit,
        written: writtenRefill,
        labelSpace: 'fit-1',
      },
    },
  } as any);
  return { baseFit, writtenRefill };
}

beforeEach(() => {
  localStorage.clear();
  resetWorkspaceGenerationForTests();
  useReadActionsStore.getState().reset();
  useConfirmedQualityFilters.setState({
    key: shownQualityKey(useBrowserStore.getState()),
    revision: 1,
    pending: 0,
    failed: null,
  });
  useWorkspaceStore.setState({ view: 'browser', plotsTab: 'plot' });
});

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = '';
  useTrackFeedStore.setState({ byStateKey: {} });
});

describe('Checkpoints Phase 1 — refill persistence & session/checkpoint round-trip', () => {
  it('persists fit and refill separately, restores refill without duplicate pass, and returns fit when turned off', () => {
    const { baseFit, writtenRefill } = seedClusteredRefillStore();
    const collected = collectFrontendState();

    // Saved clusterAssignments remain fit-only; savedClusterRefills holds the completed refill layer.
    expect((collected.clusterAssignments as Record<string, unknown>).ds1).toEqual(baseFit);
    const savedRefills = collected.savedClusterRefills as Record<string, any>;
    expect(savedRefills?.ds1).toBeTruthy();
    expect(savedRefills.ds1.workingReadIds).toEqual(['r1', 'r2', 'r3', 'r4']);
    expect(savedRefills.ds1.addedAssignments).toEqual({ r3: 0, r4: 1 });

    // Clobber live store completely, then reopen via applyImportedState (shared by session import & checkpoints).
    useBrowserStore.setState({
      clusterAssignments: {},
      clusterRefillInfo: {},
      clusterPatterns: {},
      clusterFocus: {},
    } as any);

    applyImportedState({
      datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
      overlays: [],
      has_fasta: false,
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      frontend: collected,
    });

    const restored = useBrowserStore.getState();
    // Refilled working set is live immediately without refitting!
    expect(restored.clusterAssignments.ds1).toEqual(writtenRefill);
    expect(restored.clusterRefillInfo.ds1?.base).toEqual(baseFit);
    expect(restored.clusterRefillInfo.ds1?.written).toBe(restored.clusterAssignments.ds1);

    // ZERO duplicate refill passes scheduled (even if quality revision ticks on identical filters).
    expect(refillJobs(restored)).toEqual([]);
    const bumpedGate = { revision: 99, ready: true };
    expect(refillJobs(restored, {}, bumpedGate)).toEqual([]);
    expect(
      refillIsCurrent(
        restored.clusterRefillInfo.ds1,
        refillRequestKey(restored, 'ds1', {}, bumpedGate),
        restored.clusterAssignments.ds1,
        shownQualityKey(restored),
      ),
    ).toBe(true);

    // Turning refill off restores the exact original fit (`base`).
    restoreRefilledPanels(['ds1']);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual(baseFit);
    expect(useBrowserStore.getState().clusterRefillInfo.ds1).toBeUndefined();
  });

  it('excludes out-of-working-set fit reads when reconstructing a saved refill', () => {
    // Fit had r_outside which was excluded from the working set during refill.
    const baseFit = { r1: 0, r2: 1, r_outside: 1 };
    const writtenRefill = { r1: 0, r2: 1, r3: 0 };
    seedClusteredRefillStore();
    const s0 = useBrowserStore.getState();
    const reqKey = refillRequestKey(s0, 'ds1')!;
    useBrowserStore.setState({
      clusterAssignments: { ds1: writtenRefill },
      clusterRefillInfo: {
        ds1: {
          requestKey: reqKey,
          total: 3,
          counts: { '0': 2, '1': 1 },
          added: 1,
          base: baseFit,
          written: writtenRefill,
          labelSpace: 'fit-1',
        },
      },
    } as any);

    const saved = serializeClusterRefills(useBrowserStore.getState(), {});
    expect(saved?.ds1.workingReadIds).toEqual(['r1', 'r2', 'r3']);
    expect(saved?.ds1.addedAssignments).toEqual({ r3: 0 });

    const fitOnlyState = {
      ...useBrowserStore.getState(),
      clusterAssignments: { ds1: baseFit },
      clusterRefillInfo: {},
    } as BrowserState;
    const bundle = restoreSavedClusterRefills(saved, fitOnlyState, {});
    expect(bundle.restoredKeys).toEqual(['ds1']);
    expect(bundle.clusterAssignments.ds1).toEqual(writtenRefill);
    expect('r_outside' in bundle.clusterAssignments.ds1).toBe(false);
    expect(bundle.clusterRefillInfo.ds1.base).toEqual(baseFit);
  });

  it('clears stale clusterRefillInfo when switching to a checkpoint without refill', () => {
    seedClusteredRefillStore();
    expect(useBrowserStore.getState().clusterRefillInfo.ds1).toBeTruthy();

    applyImportedState(
      {
        datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        has_fasta: false,
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: { clusterAssignments: { ds1: { r1: 0 } }, clusterFocus: {} },
      },
      { checkpointMode: true },
    );
    expect(useBrowserStore.getState().clusterRefillInfo).toEqual({});
  });
});

describe('Checkpoints Phase 1 — capture immutability, read scopes, preferences & hydration', () => {
  it('captures detached state without undo history and distinguishes empty vs unrestricted read scopes', async () => {
    seedClusteredRefillStore();
    setWorkspaceGeneration(3);
    useBrowserStore.setState({
      _historyStack: [{ label: 'step 1', timestamp: 1, state: {} as any }],
      _historyPointer: 0,
      filteredReadIds: { ds1: new Set<string>() }, // explicitly empty restriction!
      clusterFocus: {},
      clusterRefillInfo: {},
    } as any);

    const captured = await collectCheckpointState({ waitForPending: true });
    expect(captured.workspace_generation).toBe(3);
    expect('historySnapshots' in captured.frontend_state).toBe(false);
    expect('historyPointer' in captured.frontend_state).toBe(false);
    expect('publicMode' in captured.frontend_state).toBe(false);

    // Mutating the live store afterwards must not mutate captured snapshot
    useBrowserStore.setState({ chrom: 'chrX' } as any);
    expect(captured.viewport.chrom).toBe('chr19');

    // Explicitly empty filter -> included_ids: [] (not null!)
    expect(captured.panel_read_scopes.ds1.included_ids).toEqual([]);
    expect(captured.panel_read_scopes.ds1.displayed_ids).toEqual(['r3', 'r1']);

    // Unrestricted panel -> included_ids: null
    useBrowserStore.setState({ filteredReadIds: {} } as any);
    const unrestricted = collectPanelReadScopes();
    expect(unrestricted.ds1.included_ids).toBeNull();
  });

  it('preserves user darkMode, uiScale, and personal region catalogs on checkpoint restore, and starts one fresh Undo baseline', async () => {
    seedClusteredRefillStore();
    useBrowserStore.setState({
      darkMode: true,
      uiScale: 1.25,
      _historyStack: [
        { label: 'old 1', timestamp: 1, state: {} as any },
        { label: 'old 2', timestamp: 2, state: {} as any },
      ],
      _historyPointer: 1,
    } as any);
    const restoreCatalogSpy = vi.spyOn(useRegionCatalogStore.getState(), 'restoreSession');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ tracks: [] }), { status: 200 })));

    const { verification } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 5,
        checkpoint: { id: 'cp-test1234', name: 'Original clustering' },
        datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        has_fasta: false,
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: {
          darkMode: false,
          uiScale: 0.9,
          regionCatalogs: { version: 1, catalogs: [] },
          workspaceView: { view: 'plots', plotsTab: 'gallery' },
        },
        panel_read_scopes: {},
      },
      { verifyDisplayedReads: false },
    );

    expect(verification.verified).toBe(true);
    expect(isRestoringCheckpoint()).toBe(false);
    const st = useBrowserStore.getState();
    // Machine-wide preferences preserved!
    expect(st.darkMode).toBe(true);
    expect(st.uiScale).toBe(1.25);
    // Personal region library untouched!
    expect(restoreCatalogSpy).not.toHaveBeenCalled();
    // Workspace view restored!
    expect(useWorkspaceStore.getState()).toEqual({ view: 'plots', plotsTab: 'gallery' });
    // Exactly ONE fresh Undo baseline!
    expect(st._historyStack).toHaveLength(1);
    expect(st._historyStack[0].label).toBe('Restored Original clustering');
    expect(st._historyPointer).toBe(0);
  });

  it('verifies exact displayed-read identity and flags order or membership mismatches', () => {
    const scope = {
      ds1: {
        panel_id: 'ds1',
        state_key: 'ds1',
        dataset_id: 'ds1',
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        read_policy: {} as any,
        included_ids: null,
        excluded_ids: [],
        split_membership: null,
        displayed_ids: ['r1', 'r2', 'r3'],
        sample_seed: 's',
        display_mode: 'all' as const,
        downsample_count: null,
        all_reads_display_cap: 2000,
      },
    };

    const exact = verifyDisplayedReadScopes(scope, { ds1: ['r1', 'r2', 'r3'] });
    expect(exact.verified).toBe(true);
    expect(exact.panels.ds1.exactMatch).toBe(true);

    const reordered = verifyDisplayedReadScopes(scope, { ds1: ['r2', 'r1', 'r3'] });
    expect(reordered.verified).toBe(false);
    expect(reordered.panels.ds1.membershipMatch).toBe(true);
    expect(reordered.panels.ds1.orderMatch).toBe(false);

    const substituted = verifyDisplayedReadScopes(scope, { ds1: ['r1', 'r2', 'r999'] });
    expect(substituted.verified).toBe(false);
    expect(substituted.panels.ds1.missingIds).toEqual(['r3']);
    expect(substituted.panels.ds1.extraIds).toEqual(['r999']);
  });

  it('notifies subscribers when server workspace_generation advances without advancing applied generation prematurely', () => {
    const seen: Array<[number, number | null]> = [];
    const unsub = onWorkspaceGenerationAdvance((next, prev) => seen.push([next, prev]));
    adoptInitialWorkspaceGeneration(1); // authoritative initial load sets applied=1, observed=1
    observeWorkspaceGeneration(1);
    observeWorkspaceGeneration(2);
    expect(getWorkspaceGeneration()).toBe(1); // applied stays 1 until hydration commits!
    expect(getObservedWorkspaceGeneration()).toBe(2);
    observeWorkspaceGeneration(4);
    expect(getObservedWorkspaceGeneration()).toBe(4);
    setWorkspaceGeneration(4);
    expect(getWorkspaceGeneration()).toBe(4);
    unsub();
    expect(seen).toEqual([[2, 1], [4, 1]]);
  });

  it('aborts stale read-setting writes after adoptRestoredReadSettings and preserves machine BLAST DB preference in checkpoint mode', async () => {
    const fetchSpy = vi.fn().mockResolvedValue(new Response(JSON.stringify({ success: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchSpy);
    setWorkspaceGeneration(2);

    // #8: write originating before restore is aborted locally with 409 without hitting the server
    const staleOrigin = { restoreEpoch: 0, workspaceGeneration: 2 };
    adoptRestoredReadSettings({ revision: 5, quality_filters: { filters: [], set: true } });
    const res = await settingsWrite('/api/quality_filters', { filters: [] }, staleOrigin);
    expect(res.status).toBe(409);
    expect(fetchSpy).not.toHaveBeenCalled();

    // #33: checkpoint restore preserves machine BLAST DB preference without overwriting localStorage
    localStorage.setItem('fiberhmm_blast_db', '/machine/current_blast_db');
    useBrowserStore.setState({
      primer: { ...useBrowserStore.getState().primer, configBlastDb: '/machine/current_blast_db' },
    } as any);
    await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 6,
        checkpoint: { id: 'cp-blast123', name: 'Blast test' },
        datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        has_fasta: false,
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: {
          primerConfigBlastDb: '/other_machine/old_blast_db',
          panels: [{ id: 'ds1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false }],
        },
      },
      { verifyDisplayedReads: false },
    );
    expect(localStorage.getItem('fiberhmm_blast_db')).toBe('/machine/current_blast_db');
    expect(useBrowserStore.getState().primer.configBlastDb).toBe('/machine/current_blast_db');
  });

  it('flags missing panel in panel_read_scopes as verification failure instead of silently passing', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ tracks: [] }), { status: 200 })));
    const { verification } = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 7,
        checkpoint: { id: 'cp-miss1234', name: 'Missing panel' },
        datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        has_fasta: false,
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: {
          panels: [{ id: 'ds1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false }],
        },
        panel_read_scopes: {
          missing_panel: {
            panel_id: 'missing_panel',
            state_key: 'missing_panel',
            dataset_id: 'missing_ds',
            chrom: 'chr19',
            start: 1000,
            end: 5000,
            read_policy: {} as any,
            included_ids: null,
            excluded_ids: [],
            split_membership: null,
            displayed_ids: ['r1', 'r2'],
            sample_seed: 's',
            display_mode: 'all',
            downsample_count: null,
            all_reads_display_cap: 2000,
          },
        },
      },
      { verifyDisplayedReads: true, settleTimeoutMs: 500 },
    );
    expect(verification.verified).toBe(false);
    expect(verification.panels.missing_panel.missingPanel).toBe(true);
    expect(verification.panels.missing_panel.exactMatch).toBe(false);
  });

  it('waits past partial first-paint, deferred SV activity, and post-feed SV row layout shrink before verifying displayed reads', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ tracks: [] }), { status: 200 })));

    // Mount a simulated live ReadTrack DOM wrapper starting in partial first-paint state.
    const wrapper = document.createElement('div');
    wrapper.dataset.readTrackStateKey = 'ds1';
    wrapper.dataset.readTrackDatasetId = 'ds1';
    wrapper.dataset.readTrackLoading = 'false';
    wrapper.dataset.readTrackPartial = 'true';
    wrapper.dataset.readTrackRenderCount = '593';
    wrapper.dataset.readTrackFetchCount = '2000';
    const canvas = document.createElement('canvas');
    canvas.dataset.copilotTrack = 'reads';
    canvas.dataset.readTrackReady = 'true';
    wrapper.appendChild(canvas);
    document.body.appendChild(wrapper);

    const expectedIds = ['r1', 'r2', 'r3'];
    const preResizeIds = ['r1', 'r2', 'r3', 'r4_extra_before_sv_band'];

    // Simulate in-flight full-set / deferred SV read request.
    const readAct = beginActivity({
      label: 'Loading reads…',
      path: '/api/reads/compact',
      datasetIds: ['ds1'],
      tag: 'readtrack',
    });

    const restorePromise = hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 8,
        checkpoint: { id: 'cp-svsettle', name: 'SV settle test' },
        datasets: [{ id: 'ds1', label: 'Sample 1', paths: ['/tmp/a.bam'], color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        has_fasta: false,
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: {
          panels: [{ id: 'ds1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false }],
        },
        panel_read_scopes: {
          ds1: {
            panel_id: 'ds1',
            state_key: 'ds1',
            dataset_id: 'ds1',
            chrom: 'chr19',
            start: 1000,
            end: 5000,
            read_policy: {} as any,
            included_ids: null,
            excluded_ids: [],
            split_membership: null,
            displayed_ids: expectedIds,
            sample_seed: 's',
            display_mode: 'sample',
            downsample_count: null,
            all_reads_display_cap: 2000,
          },
        },
      },
      { verifyDisplayedReads: true, settleTimeoutMs: 5_000 },
    );

    // T+40ms: partial first paint populates readTrackStatus & activeReadIds (still partial + activity running).
    await new Promise(r => setTimeout(r, 40));
    useBrowserStore.setState({
      readTrackStatus: {
        ds1: { datasetId: 'ds1', chrom: 'chr19', start: 1000, end: 5000, loading: false, stale: false, fetchFailed: false, displayed: preResizeIds.length } as any,
      },
      activeReadIds: { ds1: preResizeIds },
    } as any);
    useTrackFeedStore.getState().publish('ds1', {
      datasetId: 'ds1', chrom: 'chr19', start: 1000, end: 5000,
      isReversed: false, sidebarWidth: 0, linkedOffset: 0, reads: [],
      dataChrom: 'chr19', dataStart: 1000, dataEnd: 5000,
      sv: null, svPending: true, zoomedOut: false, panScope: 'main', linked: false,
    });

    // T+140ms: full read response lands (no longer partial, activity ends), STILL at pre-SV-row height with extra read!
    await new Promise(r => setTimeout(r, 100));
    wrapper.dataset.readTrackPartial = 'false';
    readAct.end();
    useTrackFeedStore.getState().publish('ds1', {
      datasetId: 'ds1', chrom: 'chr19', start: 1000, end: 5000,
      isReversed: false, sidebarWidth: 0, linkedOffset: 0, reads: [],
      dataChrom: 'chr19', dataStart: 1000, dataEnd: 5000,
      sv: { clusters: [{ id: 'sv1' } as any], clips: [] } as any,
      svPending: false, zoomedOut: false, panScope: 'main', linked: false,
    });

    // T+220ms (within the 250ms quiet-dwell window): SvTrack mounts (+44px), ReadTrack shrinks -> exact expectedIds!
    await new Promise(r => setTimeout(r, 80));
    wrapper.dataset.readTrackRenderCount = String(expectedIds.length);
    useBrowserStore.setState({
      readTrackStatus: {
        ds1: { datasetId: 'ds1', chrom: 'chr19', start: 1000, end: 5000, loading: false, stale: false, fetchFailed: false, displayed: expectedIds.length } as any,
      },
      activeReadIds: { ds1: expectedIds },
    } as any);

    const { verification } = await restorePromise;
    expect(verification.timedOut).toBe(false);
    expect(verification.verified).toBe(true);
    expect(verification.panels.ds1.exactMatch).toBe(true);
    expect(verification.panels.ds1.actualCount).toBe(expectedIds.length);
  });
});
