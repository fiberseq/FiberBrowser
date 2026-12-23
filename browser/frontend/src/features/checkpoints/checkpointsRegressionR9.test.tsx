/**
 * Automated adversarial regression suite covering ALL frontend findings from Round 9 audit:
 * R9-H05: Peer-window preserved local edits carry matching backend previousCheckpointId, restore backend
 *         before reapplying local UI state, surface sessionStorage errors, and refuse honestly if no backend backup exists.
 * R9-H06: Pinned-read-only & Feature Hub pinned recovery summaries satisfy recoverySummaryHasWork / decideServerRecoveryOffer.
 * R9-H07: (1) Dirty protectable work with unmounted prompt host does NOT silently bypass guard (attempts backup & fails closed),
 *         (2) Visible dataset panel with unsettled readTrackStatus/activeReadIds refuses waitForPending=true capture instead of
 *             silently emitting displayed_ids:null,
 *         (3) Dependency-destructive dataset removal triggers guardDestructiveAction('before_dataset_remove').
 * R9-H09: Simulated contact_map_error during hydration sets verification.verified = false and includes contactMapError.
 * R9-M05: Empty replacement resets footprintGroups (and all post-viewport analysis fields) cleanly to initial baseline.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  useCheckpointStore,
  DEFAULT_CHECKPOINT_LIMITS,
} from '../../stores/checkpointStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useGalleryStore } from '../plots/gallery';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import {
  resetWorkspaceGenerationForTests,
  setWorkspaceGeneration,
} from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { closeCheckpointSyncChannelForTests } from './windowSync';
import { CheckpointDrawer } from './CheckpointDrawer';
import { guardDestructiveActionWithContext } from './autoCheckpoint';
import { collectCheckpointState } from './capture';
import { hydrateCheckpointPayload } from './restore';
import { decideServerRecoveryOffer, recoverySummaryHasWork } from '../../components/controls/CrashRecoveryBanner';
import { applyImportedState } from '../../api/session';
import * as sessionApi from '../../api/session';
import * as checkpointsApi from '../../api/checkpoints';
import * as datasetsApi from '../../api/datasets';
import * as launchSession from '../../utils/launchSession';
import { useDatasetActions } from '../../hooks/useDatasetActions';
import type { CheckpointRecord } from '../../api/checkpoints';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<CheckpointRecord> = {}): CheckpointRecord {
  return {
    id: 'cp-r9test01',
    project_id: 'proj-r9test01',
    name: 'Baseline',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: null,
    content_digest: 'e'.repeat(64),
    summary: { dataset_count: 1, panel_count: 1 },
    logical_bytes: 512,
    stored_bytes: 256,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 Round 9 frontend regressions', () => {
  let container: HTMLDivElement;
  let root: Root | null = null;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    localStorage.clear();
    sessionStorage.clear();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
    closeCheckpointSyncChannelForTests();
    launchSession.setLaunchOfferPending(false);
    launchSession.useLaunchUiStore.setState({ deciding: false, restoring: false, offerShown: false, lastSession: null });
    useBrowserStore.setState({
      publicMode: false,
      chrom: 'chr19',
      start: 1000,
      end: 5000,
      datasets: [{ id: 'ds1', label: 'DS1', path: '/tmp/ds1.bam', data_type: 'bam', color: '#3b82f6' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', height: 200 } as any],
      currentGenome: 'hg38',
      hasFasta: true,
      fastaPath: null,
      activeReadIds: { ds1: ['r1'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      clusterAssignments: {},
      selectedPeaks: new Set(),
      selectedFeatures: [],
      footprintGroups: [],
      compositeTracks: [],
      _historyStack: [],
      _historyIndex: -1,
    } as any);
    useReadActionsStore.getState().reset();
    useGalleryStore.setState({ entries: [] } as any);
    useConfirmedQualityFilters.setState({
      key: shownQualityKey(useBrowserStore.getState()),
      revision: 1,
      pending: 0,
      failed: null,
    });
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: true,
      launchDecisionPending: false,
      serverRecoveryOfferActive: false,
      serverRecoveryStatusUnknown: false,
      projectId: 'proj-r9test01',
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
      comparing: false,
      autoFailurePrompt: null,
    });
  });

  afterEach(() => {
    if (root) {
      act(() => { root!.unmount(); });
      root = null;
    }
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  // -------------------------------------------------------------------------
  // R9-H05 — Peer preserved local edits have a working recovery button + backend pairing
  // -------------------------------------------------------------------------
  it('R9-H05: restorePreservedLocalWork restores matching backend checkpoint then reapplies local frontend edits, and refuses honestly without backend backup', async () => {
    const prevCp = makeRecord({ id: 'cp-peer-prev', name: 'Before peer replace' });
    useCheckpointStore.setState({
      checkpoints: [prevCp],
      externalReplaceNotice: {
        checkpointName: 'Peer Target',
        previousCheckpointId: prevCp.id,
        hadLocalChanges: true,
        preservedLocalSnapshot: {
          generation: 3,
          savedAt: new Date().toISOString(),
          projectId: 'proj-r9test01',
          previousCheckpointId: prevCp.id,
          previousBackendVerified: true,
          frontendState: { chrom: 'chr7', start: 2200, end: 4400, selectedPeaks: [77] },
          storageWarning: 'sessionStorage full',
        },
      },
    });

    const restoreByIdSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreById').mockResolvedValue(true);
    root = createRoot(container);
    await act(async () => { root!.render(<CheckpointDrawer />); });

    // Banner surfaces storage warning AND working Restore my local edits button!
    const btn = document.body.querySelector('[data-testid="external-replace-restore-local"]') as HTMLButtonElement | null;
    expect(btn).not.toBeNull();
    expect(document.body.textContent).toContain('sessionStorage full');

    await act(async () => { btn!.click(); });
    expect(restoreByIdSpy).toHaveBeenCalledWith(prevCp.id, {
      skipAutoBackup: false,
      expectedProjectId: 'proj-r9test01',
      preserveExternalNotice: true,
    });
    expect(useBrowserStore.getState().chrom).toBe('chr7');
    expect(useBrowserStore.getState().selectedPeaks.has(77)).toBe(true);
    expect(useCheckpointStore.getState().dirtySinceCheckpoint).toBe(true);
    expect(useCheckpointStore.getState().externalReplaceNotice).toBeNull();

    // Without matching previousCheckpointId, refuses honestly rather than pretending frontend restores backend!
    useCheckpointStore.setState({
      externalReplaceNotice: {
        checkpointName: 'Peer Target',
        previousCheckpointId: null,
        hadLocalChanges: true,
        preservedLocalSnapshot: {
          generation: 3,
          savedAt: new Date().toISOString(),
          previousCheckpointId: null,
          frontendState: { chrom: 'chr7', start: 2200, end: 4400 },
        },
      },
    });
    const okNoBackend = await useCheckpointStore.getState().restorePreservedLocalWork();
    expect(okNoBackend).toBe(false);
    expect(useCheckpointStore.getState().error?.code).toBe('peer_backend_unrecoverable');
  });

  // -------------------------------------------------------------------------
  // R9-H06 — Pinned-read-only & Hub-pinned recovery summaries recognized as protectable work
  // -------------------------------------------------------------------------
  it('R9-H06: recoverySummaryHasWork and decideServerRecoveryOffer recognize pinned_reads_count and hub_pinned_count', () => {
    expect(recoverySummaryHasWork({ dataset_count: 0, panel_count: 0, pinned_reads_count: 1 })).toBe(true);
    expect(recoverySummaryHasWork({ dataset_count: 0, panel_count: 0, hub_pinned_count: 2 })).toBe(true);
    const offer = decideServerRecoveryOffer(
      {
        success: true,
        project_id: 'proj-pin01',
        launch: { boot_id: 'boot-2', previous_exit: 'crash', previous_boot_id: 'boot-1' },
        recovery: {
          project_id: 'proj-pin01',
          updated_at: new Date().toISOString(),
          boot_id: 'boot-1',
          content_digest: 'dig-pin',
          summary: { dataset_count: 0, panel_count: 0, pinned_reads_count: 1, has_work: true },
        },
        checkpoints_count: 0,
      } as any,
      null,
    );
    expect(offer).toBe('recover');
  });

  // -------------------------------------------------------------------------
  // R9-H07 — Unmounted prompt host fails closed; unsettled visible panel refuses capture;
  //          dependency-destructive dataset removal is guarded
  // -------------------------------------------------------------------------
  it('R9-H07: dirty work with unmounted prompt host fails closed, unsettled visible panel refuses capture, and clustered dataset removal is guarded', async () => {
    // 1) Dirty work with unmounted prompt host MUST NOT bypass guard; if backup fails, fails closed!
    useCheckpointStore.setState({
      autoPromptHostMounted: false,
      dirtySinceCheckpoint: true,
      initialized: true,
    });
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
      Object.assign(new Error('Remote source unsupported'), { code: 'unsupported_remote_source', category: 'unsupported' }),
    );
    const resUnmounted = await guardDestructiveActionWithContext({
      reason: 'before_session_replace',
      name: 'Before replace',
      actionLabel: 'replace session',
    });
    expect(resUnmounted.proceed).toBe(false);
    expect(resUnmounted.backupCreated).toBe(false);

    // 2) Visible dataset panel with unsettled readTrackStatus / missing activeReadIds refuses waitForPending=true capture!
    useBrowserStore.setState({
      activeReadIds: {},
      readTrackStatus: {},
    } as any);
    await expect(
      collectCheckpointState({ waitForPending: true, timeoutMs: 250 }),
    ).rejects.toThrow(/settled|loading/i);

    // 3) Removing a dataset with dependent clustering triggers safety checkpoint guard and aborts when guard denies!
    useBrowserStore.setState({
      activeReadIds: { ds1: ['r1'] },
      readTrackStatus: { ds1: { loading: false, stale: false, fetchFailed: false, chrom: 'chr19', start: 1000, end: 5000 } },
      clusterAssignments: { ds1: { r1: 0 } },
    } as any);
    useCheckpointStore.setState({ autoPromptHostMounted: true, dirtySinceCheckpoint: true });
    vi.spyOn(useCheckpointStore.getState(), 'saveAutomatic').mockResolvedValueOnce({
      proceed: false,
      checkpointId: null,
    });
    const removeApiSpy = vi.spyOn(datasetsApi, 'removeDataset').mockResolvedValue({ success: true } as any);

    let removeFn!: (id: string) => Promise<void>;
    function Host() {
      const actions = useDatasetActions(() => {});
      removeFn = actions.handleRemove;
      return null;
    }
    root = createRoot(container);
    await act(async () => { root!.render(<Host />); });
    await act(async () => { await removeFn('ds1'); });
    expect(removeApiSpy).not.toHaveBeenCalled();
  });

  // -------------------------------------------------------------------------
  // R9-H09 — Contact-map reload error marks hydration verification failed
  // -------------------------------------------------------------------------
  it('R9-H09: hydrateCheckpointPayload flags contact_map_error as verification failure (verified=false)', async () => {
    setWorkspaceGeneration(1);
    vi.spyOn(sessionApi, 'hydrateServerImportResult').mockResolvedValue({
      success: true,
      results: { contact_map_error: 'Contact map file not found' },
    } as any);

    const out = await hydrateCheckpointPayload(
      {
        success: true,
        workspace_generation: 2,
        checkpoint: { id: 'cp-cm', name: 'With Contact Map' },
        panel_read_scopes: {},
        results: { contact_map_error: 'Contact map file not found' },
      } as any,
      { verifyDisplayedReads: true },
    );
    expect(out.verification.verified).toBe(false);
    expect(out.verification.contactMapError).toContain('Contact map file not found');
  });

  // -------------------------------------------------------------------------
  // R9-M05 — Empty replacement clears footprintGroups (and all post-viewport analysis fields)
  // -------------------------------------------------------------------------
  it('R9-M05: empty replacement resets footprintGroups to baseline', () => {
    useBrowserStore.setState({
      footprintGroups: [{ id: 'fg-1', name: 'Group 1', intervals: [[100, 200]] } as any],
    } as any);
    applyImportedState({ viewport: {}, frontend: {} }, { checkpointMode: true });
    expect(useBrowserStore.getState().footprintGroups).toEqual([]);
  });
});
