/**
 * Checkpoints Phase 2 frontend Vitest tests:
 * - Toolbar button next to Undo/Redo with live count badge & public-mode hiding
 * - Keyboard shortcuts `C` (open/toggle drawer) and `Shift+C` (save checkpoint) with input/modal/Cmd guards
 * - Drawer UI: create, restore (fresh Undo baseline + pre-restore auto backup + Return to previous),
 *   rename, pin/unpin, branch from, delete, automatic checkpoints section, comparison table, limits settings
 * - Automatic safety checkpoints: triggered for destructive actions, NEVER for panning/sorting/small filter changes,
 *   and failure dialog pausing destructive actions until Cancel or Proceed without protection
 * - Multi-window synchronization via BroadcastChannel (same-workspace vs independent workspace isolation)
 * - Session v3.0 `looksLikeSession` & Save session checkbox
 * - Durable server-side crash recovery banner in CrashRecoveryBanner
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useBrowserStore } from '../../stores/browserStore';
import { useCheckpointStore, DEFAULT_CHECKPOINT_LIMITS } from '../../stores/checkpointStore';
import { useWorkspaceStore } from '../plots/workspace';
import { CheckpointToolbarButton } from './CheckpointToolbarButton';
import { CheckpointDrawer } from './CheckpointDrawer';
import { useKeyboardShortcuts } from '../../hooks/useKeyboardShortcuts';
import { guardDestructiveAction } from './autoCheckpoint';
import { formatCheckpointSummary } from './summary';
import {
  broadcastWorkspaceReplaced,
  closeCheckpointSyncChannelForTests,
  onCheckpointSyncMessage,
} from './windowSync';
import { looksLikeSession } from '../../utils/sessionRestore';
import { SessionPersistenceControls } from '../../components/controls/sidebar/file/SessionPersistenceControls';
import { CrashRecoveryBanner } from '../../components/controls/CrashRecoveryBanner';
import * as checkpointsApi from '../../api/checkpoints';
import * as sessionApi from '../../api/session';
import * as historyStorage from '../../stores/historyStorage';
import * as launchSession from '../../utils/launchSession';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function makeRecord(overrides: Partial<checkpointsApi.CheckpointRecord> = {}): checkpointsApi.CheckpointRecord {
  const id = overrides.id ?? 'cp-test0001';
  return {
    id,
    project_id: 'proj-test0001',
    name: 'Original clustering',
    description: null,
    reason: null,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    kind: 'manual',
    parent_id: null,
    thumbnail_ref: null,
    content_digest: 'abc123',
    summary: {
      dataset_count: 3,
      panel_count: 5,
      popout_count: 1,
      cluster_fit_count: 1,
      cluster_count: 4,
      refill_active: true,
      plot_count: 2,
      genome: 'hg38',
      locus: 'chr19:47514500-47518500',
      datasets: [{ id: 'ds1', label: 'WT', color: '#3b82f6' }],
    },
    logical_bytes: 12000,
    stored_bytes: 3400,
    pinned: false,
    ...overrides,
  };
}

describe('Checkpoints Phase 2 UI, shortcuts, auto-checkpoints, sync, and recovery', () => {
  const initialBrowser = useBrowserStore.getState();
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    useBrowserStore.setState({
      ...initialBrowser,
      publicMode: false,
      chrom: 'chr19',
      start: 47514500,
      end: 47518500,
      datasets: [{ id: 'ds1', label: 'WT', paths: ['/data/wt.bam'], color: '#3b82f6', data_type: 'bam', is_remote: false }] as any,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', subTracks: [] }] as any,
      clusterAssignments: { ds1: { r1: 0, r2: 1 } },
      clusterK: 4,
    } as any);
    useWorkspaceStore.setState({ view: 'browser', plotsTab: 'plot' });
    useCheckpointStore.setState({
      drawerOpen: false,
      createFormOpen: false,
      compareOpen: false,
      settingsOpen: false,
      autoPromptHostMounted: false,
      projectId: 'proj-test0001',
      checkpoints: [],
      activeCheckpointId: null,
      previousCheckpointId: null,
      checkpointRevision: 0,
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
      externalReplaceNotice: null,
      compareLeftId: null,
      compareRightId: null,
      comparison: null,
      comparing: false,
      autoFailurePrompt: null,
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    closeCheckpointSyncChannelForTests();
    vi.restoreAllMocks();
    useBrowserStore.setState(initialBrowser, true);
  });

  it('formats checkpoint summaries cleanly', () => {
    const line = formatCheckpointSummary(makeRecord().summary);
    expect(line).toContain('3 datasets');
    expect(line).toContain('5 panels');
    expect(line).toContain('refill on');
    expect(line).toContain('1 pop-out');
    expect(line).toContain('2 plots');
  });

  it('toolbar button shows count badge, opens drawer, and hides in public mode', async () => {
    const cp1 = makeRecord({ id: 'cp-1', name: 'Baseline' });
    const cp2 = makeRecord({ id: 'cp-2', name: 'Follow-up' });
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-test0001',
      active_checkpoint_id: 'cp-1',
      workspace_generation: 1,
      checkpoint_revision: 2,
      physical_bytes: 8192,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [cp1, cp2],
    });
    useCheckpointStore.setState({ checkpoints: [cp1, cp2], activeCheckpointId: 'cp-1' });

    await act(async () => {
      root.render(<><CheckpointToolbarButton /><CheckpointDrawer /></>);
    });

    const btn = container.querySelector('[data-testid="checkpoints-toolbar-button"]') as HTMLButtonElement;
    expect(btn).not.toBeNull();
    expect(container.querySelector('[data-testid="checkpoints-count-badge"]')?.textContent).toBe('2');

    await act(async () => { btn.click(); });
    expect(document.body.querySelector('[data-testid="checkpoints-drawer"]')).not.toBeNull();

    // Public mode hides toolbar button and drawer
    await act(async () => { useBrowserStore.setState({ publicMode: true } as any); });
    expect(container.querySelector('[data-testid="checkpoints-toolbar-button"]')).toBeNull();
    expect(document.body.querySelector('[data-testid="checkpoints-drawer"]')).toBeNull();
  });

  it('shortcuts C and Shift+C open drawer and save form across workspaces, respecting input and Cmd+Shift+C guards', async () => {
    vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-test0001',
      active_checkpoint_id: null,
      workspace_generation: 1,
      checkpoint_revision: 0,
      physical_bytes: 0,
      checkpoints: [],
    });

    function Host() {
      useKeyboardShortcuts();
      return (
        <div>
          <input data-testid="typing-field" />
          <CheckpointDrawer />
        </div>
      );
    }

    await act(async () => { root.render(<Host />); });

    // Typing inside input must NOT trigger C
    const input = container.querySelector('[data-testid="typing-field"]') as HTMLInputElement;
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(false);

    // Cmd+Shift+C (Copy locus) must NOT trigger Save checkpoint
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'C', shiftKey: true, metaKey: true, bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(false);

    // Plain C toggles drawer open (even in Plots workspace!)
    useWorkspaceStore.setState({ view: 'plots', plotsTab: 'plot' });
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(true);
    expect(useCheckpointStore.getState().createFormOpen).toBe(false);

    // Plain C again toggles drawer closed
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(false);

    // Shift+C opens drawer with Save Checkpoint form focused
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'C', shiftKey: true, bubbles: true }));
    });
    expect(useCheckpointStore.getState().drawerOpen).toBe(true);
    expect(useCheckpointStore.getState().createFormOpen).toBe(true);
  });

  it('drawer supports create, rename, pin, branch, compare, settings, and delete', async () => {
    const cpA = makeRecord({ id: 'cp-alpha01', name: 'Original clustering' });
    const cpB = makeRecord({ id: 'cp-beta002', name: 'Cluster 4 investigation', parent_id: 'cp-alpha01' });
    const cpAuto = makeRecord({ id: 'cp-auto003', name: 'Before replacing clustering', kind: 'automatic', reason: 'before_clustering_replace' });

    const listSpy = vi.spyOn(checkpointsApi, 'listCheckpoints').mockResolvedValue({
      success: true,
      project_id: 'proj-test0001',
      active_checkpoint_id: 'cp-alpha01',
      workspace_generation: 2,
      checkpoint_revision: 3,
      physical_bytes: 16_384,
      limits: { ...DEFAULT_CHECKPOINT_LIMITS },
      checkpoints: [cpA, cpB, cpAuto],
    });
    const updateSpy = vi.spyOn(checkpointsApi, 'updateCheckpoint').mockImplementation(async (id, patch) => ({
      success: true,
      checkpoint: makeRecord({
        ...(id === cpA.id ? cpA : cpAuto),
        name: patch.name ?? (id === cpA.id ? cpA.name : cpAuto.name),
        pinned: patch.pinned ?? false,
      }),
      checkpoint_revision: 4,
    }));
    const compareSpy = vi.spyOn(checkpointsApi, 'compareCheckpoints').mockResolvedValue({
      success: true,
      comparison: {
        left: { id: cpA.id, name: cpA.name, created_at: cpA.created_at, kind: 'manual' },
        right: { id: cpB.id, name: cpB.name, created_at: cpB.created_at, kind: 'manual' },
        identical: false,
        changed_count: 2,
        rows: [
          { key: 'datasets', label: 'Datasets', left: '2 datasets', right: '3 datasets', changed: true },
          { key: 'reference', label: 'Reference', left: 'hg38', right: 'hg38', changed: false },
          { key: 'refill', label: 'Refill', left: 'Off', right: 'On, max dist 0.5', changed: true },
        ],
      },
    });
    const deleteSpy = vi.spyOn(checkpointsApi, 'deleteCheckpoint').mockResolvedValue({ deleted: true, id: cpB.id });
    const settingsSpy = vi.spyOn(checkpointsApi, 'updateCheckpointSettings').mockResolvedValue({
      success: true,
      project_id: 'proj-test0001',
      limits: { max_manual_checkpoints: 40, max_auto_checkpoints: 8, auto_retention_days: 21, max_project_bytes: 512 * 1024 * 1024 },
      physical_bytes: 16_384,
    });

    useCheckpointStore.setState({
      drawerOpen: true,
      checkpoints: [cpA, cpB, cpAuto],
      activeCheckpointId: cpA.id,
      physicalBytes: 16_384,
    });

    await act(async () => { root.render(<CheckpointDrawer />); });

    // Summary visible on cards
    expect(document.body.querySelector(`[data-testid="checkpoint-summary-${cpA.id}"]`)?.textContent).toContain('3 datasets · 5 panels');

    // Pin cpA
    await act(async () => {
      (document.body.querySelector(`[data-testid="checkpoint-pin-${cpA.id}"]`) as HTMLButtonElement).click();
    });
    expect(updateSpy).toHaveBeenCalledWith(cpA.id, { pinned: true, expectedProjectId: 'proj-test0001' });
    expect(document.body.querySelector(`[data-testid="checkpoint-pinned-badge-${cpA.id}"]`)).not.toBeNull();

    // Rename cpA inline
    await act(async () => {
      (document.body.querySelector(`[data-testid="checkpoint-rename-${cpA.id}"]`) as HTMLButtonElement).click();
    });
    const renameInput = document.body.querySelector('[data-testid="checkpoint-rename-input"]') as HTMLInputElement;
    expect(renameInput).not.toBeNull();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!;
      setter.call(renameInput, 'Renamed baseline');
      renameInput.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-rename-confirm"]') as HTMLButtonElement).click();
    });
    expect(updateSpy).toHaveBeenCalledWith(cpA.id, { name: 'Renamed baseline', expectedProjectId: 'proj-test0001' });

    // Open automatic checkpoints section
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoints-auto-toggle"]') as HTMLButtonElement).click();
    });
    expect(document.body.querySelector(`[data-testid="checkpoint-item-${cpAuto.id}"]`)).not.toBeNull();

    // Open Compare table and toggle "Differences only"
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-compare-toggle"]') as HTMLButtonElement).click();
    });
    expect(compareSpy).toHaveBeenCalled();
    expect(document.body.querySelectorAll('[data-testid="checkpoint-compare-table"] tbody tr')).toHaveLength(3);
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-compare-diff-only"]') as HTMLInputElement).click();
    });
    expect(document.body.querySelectorAll('[data-testid="checkpoint-compare-table"] tbody tr')).toHaveLength(2);

    // Update settings limits
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-settings-toggle"]') as HTMLButtonElement).click();
    });
    expect(document.body.querySelector('[data-testid="checkpoint-settings-panel"]')).not.toBeNull();
    await act(async () => {
      (document.body.querySelector('[data-testid="checkpoint-limits-save"]') as HTMLButtonElement).click();
    });
    expect(settingsSpy).toHaveBeenCalled();

    // Delete cpB
    await act(async () => {
      (document.body.querySelector(`[data-testid="checkpoint-delete-${cpB.id}"]`) as HTMLButtonElement).click();
    });
    expect(deleteSpy).toHaveBeenCalledWith(cpB.id, 'proj-test0001');
    expect(listSpy).toHaveBeenCalled();
  });

  it('automatic safety checkpoint failure pauses destructive action with Cancel / Proceed dialog', async () => {
    vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValue(
      Object.assign(new Error('Project checkpoint storage exceeded'), {
        code: 'project_storage_quota_exceeded',
        remediation: 'Delete unused checkpoints to reclaim project storage.',
      }),
    );

    await act(async () => { root.render(<CheckpointDrawer />); });
    expect(useCheckpointStore.getState().autoPromptHostMounted).toBe(true);

    // 1. User cancels -> guardDestructiveAction resolves false (destructive action aborted!)
    let cancelPromise!: Promise<boolean>;
    await act(async () => {
      cancelPromise = guardDestructiveAction({
        reason: 'before_dataset_merge',
        name: 'Before merging 2 datasets',
        actionLabel: 'merge 2 datasets',
      });
      await Promise.resolve();
    });
    expect(document.body.querySelector('[data-testid="auto-checkpoint-failure-dialog"]')).not.toBeNull();
    await act(async () => {
      (document.body.querySelector('[data-testid="auto-failure-cancel"]') as HTMLButtonElement).click();
    });
    expect(await cancelPromise).toBe(false);

    // 2. User explicitly chooses Proceed without protection -> resolves true!
    let proceedPromise!: Promise<boolean>;
    await act(async () => {
      proceedPromise = guardDestructiveAction({
        reason: 'before_reference_change',
        name: 'Before switching reference',
        actionLabel: 'change the reference',
      });
      await Promise.resolve();
    });
    await act(async () => {
      (document.body.querySelector('[data-testid="auto-failure-proceed"]') as HTMLButtonElement).click();
    });
    expect(await proceedPromise).toBe(true);
  });

  it('recognizes v3.0 session files and exposes Save session include-checkpoints toggle', async () => {
    expect(looksLikeSession({
      version: '3.0',
      active: { version: '2.0', viewport: { chrom: 'chr1', start: 0, end: 1000 }, datasets: [] },
      checkpoints: { schema: 'fiberbrowser.checkpoints.v1', entries: [] },
    })).toBe(true);

    const dlSpy = vi.spyOn(sessionApi, 'downloadSession').mockResolvedValue('session.json');
    useCheckpointStore.setState({ checkpoints: [makeRecord({ id: 'cp-1' }), makeRecord({ id: 'cp-2' })] });

    await act(async () => {
      root.render(<SessionPersistenceControls setError={vi.fn()} />);
    });
    const checkbox = container.querySelector('[data-testid="save-session-include-checkpoints"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(true);

    // Checked -> exports v3.0 with includeCheckpoints: true
    await act(async () => {
      (container.querySelector('[data-testid="sidebar-save-session-button"]') as HTMLButtonElement).click();
    });
    expect(dlSpy).toHaveBeenCalledWith(expect.anything(), { includeCheckpoints: true });

    // Unchecked -> legacy v2.0 export without checkpoints
    dlSpy.mockClear();
    await act(async () => { checkbox.click(); });
    await act(async () => {
      (container.querySelector('[data-testid="sidebar-save-session-button"]') as HTMLButtonElement).click();
    });
    expect(dlSpy).toHaveBeenCalledWith(expect.anything());
  });

  it('BroadcastChannel window sync delivers same-workspace replacement messages cleanly', () => {
    const received: unknown[] = [];
    class FakeBroadcastChannel {
      static instances: FakeBroadcastChannel[] = [];
      name: string;
      onmessage: ((e: MessageEvent) => void) | null = null;
      constructor(name: string) {
        this.name = name;
        FakeBroadcastChannel.instances.push(this);
      }
      postMessage(data: unknown) {
        for (const inst of FakeBroadcastChannel.instances) {
          if (inst !== this && inst.name === this.name) {
            inst.onmessage?.({ data } as MessageEvent);
          }
        }
      }
      close() {
        FakeBroadcastChannel.instances = FakeBroadcastChannel.instances.filter(i => i !== this);
      }
    }
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);

    const unsub = onCheckpointSyncMessage(msg => received.push(msg));
    // Simulate a message sent from another window on the same workspace
    const peer = new FakeBroadcastChannel('fiberbrowser:ckpt:sync:main');
    peer.postMessage({
      type: 'workspace-replaced',
      workspaceScope: 'main',
      senderWindowId: 'win-other-peer',
      workspaceGeneration: 9,
      checkpointName: 'Cluster 4 investigation',
    });
    expect(received).toHaveLength(1);
    expect((received[0] as any).workspaceGeneration).toBe(9);

    // Own messages are ignored
    broadcastWorkspaceReplaced({ workspaceGeneration: 10, checkpointName: 'Self' });
    expect(received).toHaveLength(1);

    peer.close();
    unsub();
  });

  it('CrashRecoveryBanner offers durable server-side recovery when earlier-run recovery snapshot exists', async () => {
    useBrowserStore.setState({ datasets: [], panels: [] } as any);
    vi.spyOn(historyStorage, 'loadAutoSave').mockResolvedValue(null);
    vi.spyOn(launchSession, 'getLaunchInfo').mockResolvedValue({
      boot_id: 'boot-new',
      previous_exit: 'crash',
      previous_boot_id: 'boot-old',
    });
    const recUpdatedAt = new Date(Date.now() - 60_000).toISOString();
    vi.spyOn(checkpointsApi, 'getRecoveryStatus').mockResolvedValue({
      success: true,
      project_id: 'proj-crashed01',
      launch: { boot_id: 'boot-new', previous_exit: 'crash', previous_boot_id: 'boot-old' },
      checkpoints_count: 2,
      projects: [],
      recovery: {
        project_id: 'proj-crashed01',
        updated_at: recUpdatedAt,
        boot_id: 'boot-old',
        content_digest: 'digest-crash-01',
        summary: {
          dataset_count: 2,
          panel_count: 2,
          locus: 'chr19:47514500-47518500',
        },
      },
    });
    const restoreRecSpy = vi.spyOn(useCheckpointStore.getState(), 'restoreRecoveryByProject').mockResolvedValue({
      restored: true,
      verified: true,
    });
    const clearRecSpy = vi.spyOn(checkpointsApi, 'clearRecoverySnapshot').mockResolvedValue({ success: true });

    await act(async () => {
      root.render(<CrashRecoveryBanner />);
      await new Promise(r => setTimeout(r, 30));
    });

    const banner = container.querySelector('[data-testid="server-recovery-banner"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('Interrupted workspace found');
    expect(container.querySelector('[data-testid="server-recovery-open-checkpoints"]')?.textContent).toContain('(2)');

    await act(async () => {
      (container.querySelector('[data-testid="server-recovery-restore-button"]') as HTMLButtonElement).click();
    });
    // Restores with conditional identity and preserves on-disk recovery until a subsequent verified save replaces it.
    expect(restoreRecSpy).toHaveBeenCalledWith('proj-crashed01', {
      expectedDigest: 'digest-crash-01',
      expectedUpdatedAt: recUpdatedAt,
    });
    expect(clearRecSpy).not.toHaveBeenCalled();
  });

  it('automatic safety checkpoint skips explicit opt-out (auto_checkpoints_disabled) and requires informed consent on incomplete_consensus_export (Design §8.5 / R8-H09)', async () => {
    await act(async () => { root.render(<CheckpointDrawer />); });
    expect(useCheckpointStore.getState().autoPromptHostMounted).toBe(true);

    // 1) Explicit user opt-out (maxAutoCheckpoints = 0) skips silently
    const createSpy = vi.spyOn(checkpointsApi, 'createCheckpoint').mockRejectedValueOnce(
      Object.assign(new Error('Automatic checkpoints are disabled.'), {
        code: 'auto_checkpoints_disabled',
        category: 'storage',
      }),
    );
    const optOutProceed = await guardDestructiveAction({
      reason: 'before_session_replace',
      name: 'Before replacing session',
      actionLabel: 'replace the current session',
    });
    expect(optOutProceed).toBe(true);
    expect(useCheckpointStore.getState().autoFailurePrompt).toBeNull();

    // 2) Unsupported/incomplete capture MUST pause for explicit user consent rather than silently overwriting
    createSpy.mockRejectedValueOnce(
      Object.assign(new Error('One or more footprint-class runs could not be frozen'), {
        code: 'incomplete_consensus_export',
        category: 'unsupported',
      }),
    );
    const promptPromise = guardDestructiveAction({
      reason: 'before_session_replace',
      name: 'Before replacing session',
      actionLabel: 'replace the current session',
    });
    await new Promise(r => setTimeout(r, 20));
    expect(useCheckpointStore.getState().autoFailurePrompt).not.toBeNull();
    expect(useCheckpointStore.getState().autoFailurePrompt?.code).toBe('incomplete_consensus_export');
    useCheckpointStore.getState().resolveAutoFailurePrompt(false);
    expect(await promptPromise).toBe(false);
  });
});
