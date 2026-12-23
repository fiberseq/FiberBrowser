/**
 * Checkpoints persistent side drawer + automatic safety failure modal + external
 * replacement banner (Checkpoints Phase 2).
 *
 * Accessible from Browser, Plots, and Feature Hub views via the toolbar Checkpoints
 * button, shortcut `C` (open drawer), `Shift+C` (save checkpoint), or Command Palette.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useBrowserStore } from '../../stores/browserStore';
import {
  canSkipCheckpointAutoBackup,
  useCheckpointStore,
} from '../../stores/checkpointStore';
import {
  checkpointThumbnailUrl,
  type CheckpointRecord,
} from '../../api/checkpoints';
import {
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Pencil,
  Plus,
  RotateCcw,
  Settings,
  Trash,
  X,
} from '../../components/ui/Icons';
import { CheckpointCompare } from './CheckpointCompare';
import {
  checkpointsEnabledHere,
  formatBytesCompact,
  formatCheckpointSummary,
  formatCheckpointTime,
  generateDefaultCheckpointName,
  parentCheckpointName,
} from './summary';

export function CheckpointDrawer() {
  const publicMode = useBrowserStore(s => s.publicMode);
  const drawerOpen = useCheckpointStore(s => s.drawerOpen);
  const createFormOpen = useCheckpointStore(s => s.createFormOpen);
  const compareOpen = useCheckpointStore(s => s.compareOpen);
  const settingsOpen = useCheckpointStore(s => s.settingsOpen);

  const projectId = useCheckpointStore(s => s.projectId);
  const checkpoints = useCheckpointStore(s => s.checkpoints);
  const activeCheckpointId = useCheckpointStore(s => s.activeCheckpointId);
  const previousCheckpointId = useCheckpointStore(s => s.previousCheckpointId);
  const physicalBytes = useCheckpointStore(s => s.physicalBytes);
  const limits = useCheckpointStore(s => s.limits);
  const loading = useCheckpointStore(s => s.loading);
  const busy = useCheckpointStore(s => s.busy);
  const busyMessage = useCheckpointStore(s => s.busyMessage);
  const error = useCheckpointStore(s => s.error);
  const dirtySinceCheckpoint = useCheckpointStore(s => s.dirtySinceCheckpoint);
  const changeCountSinceCheckpoint = useCheckpointStore(s => s.changeCountSinceCheckpoint);
  const verificationFailed = useCheckpointStore(s => s.verificationFailed);
  const lastVerificationWarning = useCheckpointStore(s => s.lastVerificationWarning);
  const externalReplaceNotice = useCheckpointStore(s => s.externalReplaceNotice);
  const autoFailurePrompt = useCheckpointStore(s => s.autoFailurePrompt);

  const compareLeftId = useCheckpointStore(s => s.compareLeftId);
  const compareRightId = useCheckpointStore(s => s.compareRightId);
  const comparison = useCheckpointStore(s => s.comparison);
  const comparisonProjectId = useCheckpointStore(s => s.comparisonProjectId);
  const comparing = useCheckpointStore(s => s.comparing);

  const closeDrawer = useCheckpointStore(s => s.closeDrawer);
  const openSaveForm = useCheckpointStore(s => s.openSaveForm);
  const closeSaveForm = useCheckpointStore(s => s.closeSaveForm);
  const openCompare = useCheckpointStore(s => s.openCompare);
  const closeCompare = useCheckpointStore(s => s.closeCompare);
  const setComparePair = useCheckpointStore(s => s.setComparePair);
  const setSettingsOpen = useCheckpointStore(s => s.setSettingsOpen);
  const setAutoPromptHostMounted = useCheckpointStore(s => s.setAutoPromptHostMounted);
  const clearError = useCheckpointStore(s => s.clearError);
  const dismissVerificationWarning = useCheckpointStore(s => s.dismissVerificationWarning);
  const dismissExternalReplaceNotice = useCheckpointStore(s => s.dismissExternalReplaceNotice);
  const saveManual = useCheckpointStore(s => s.saveManual);
  const restoreById = useCheckpointStore(s => s.restoreById);
  const restorePreservedLocalWork = useCheckpointStore(s => s.restorePreservedLocalWork);
  const restoreRecoveryByProject = useCheckpointStore(s => s.restoreRecoveryByProject);
  const branchFrom = useCheckpointStore(s => s.branchFrom);
  const renameById = useCheckpointStore(s => s.renameById);
  const togglePin = useCheckpointStore(s => s.togglePin);
  const deleteById = useCheckpointStore(s => s.deleteById);
  const updateLimits = useCheckpointStore(s => s.updateLimits);
  const resolveAutoFailurePrompt = useCheckpointStore(s => s.resolveAutoFailurePrompt);

  const [newName, setNewName] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [autoSectionOpen, setAutoSectionOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState('');
  const [branchingId, setBranchingId] = useState<string | null>(null);
  const [branchName, setBranchName] = useState('');

  // Settings form state
  const [limitManual, setLimitManual] = useState(limits.max_manual_checkpoints);
  const [limitAuto, setLimitAuto] = useState(limits.max_auto_checkpoints);
  const [limitDays, setLimitDays] = useState(limits.auto_retention_days);
  const [limitMb, setLimitMb] = useState(Math.round(limits.max_project_bytes / (1024 * 1024)));

  const nameInputRef = useRef<HTMLInputElement>(null);
  const prevCreateFormOpenRef = useRef(false);
  const prevSettingsOpenRef = useRef(false);
  const prevSettingsProjectRef = useRef<string | null>(null);

  useEffect(() => {
    if (publicMode || !checkpointsEnabledHere()) return;
    setAutoPromptHostMounted(true);
    return () => setAutoPromptHostMounted(false);
  }, [publicMode, setAutoPromptHostMounted]);

  // Initialize retention-settings draft ONLY when opening settings or switching projects
  // so background metadata refreshes never erase unfinished user edits.
  useEffect(() => {
    const opening = settingsOpen && !prevSettingsOpenRef.current;
    const projectChanged = settingsOpen && projectId !== prevSettingsProjectRef.current;
    prevSettingsOpenRef.current = settingsOpen;
    prevSettingsProjectRef.current = projectId;
    if (!opening && !projectChanged) return;
    const currentLimits = useCheckpointStore.getState().limits;
    setLimitManual(currentLimits.max_manual_checkpoints);
    setLimitAuto(currentLimits.max_auto_checkpoints);
    setLimitDays(currentLimits.auto_retention_days);
    setLimitMb(Math.max(1, Math.round(currentLimits.max_project_bytes / (1024 * 1024))));
  }, [settingsOpen, projectId]);

  useEffect(() => {
    const opening = createFormOpen && !prevCreateFormOpenRef.current;
    prevCreateFormOpenRef.current = createFormOpen;
    if (!opening) return;
    const manualCount = useCheckpointStore.getState().checkpoints.filter(c => c.kind !== 'automatic').length;
    setNewName(generateDefaultCheckpointName(useBrowserStore.getState(), manualCount));
    setNewDesc('');
    requestAnimationFrame(() => {
      nameInputRef.current?.focus();
      nameInputRef.current?.select();
    });
  }, [createFormOpen]);

  // Close drawer on Escape when no inline modal/input consumes it.
  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (autoFailurePrompt) return;
      if (editingId) {
        e.stopPropagation();
        setEditingId(null);
        return;
      }
      if (branchingId) {
        e.stopPropagation();
        setBranchingId(null);
        return;
      }
      if (createFormOpen) {
        e.stopPropagation();
        closeSaveForm();
        return;
      }
      if (settingsOpen) {
        e.stopPropagation();
        setSettingsOpen(false);
        return;
      }
      e.stopPropagation();
      closeDrawer();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [drawerOpen, autoFailurePrompt, editingId, branchingId, createFormOpen, settingsOpen, closeDrawer, closeSaveForm, setSettingsOpen]);

  const manualCheckpoints = useMemo(
    () => [...checkpoints].filter(c => c.kind !== 'automatic').reverse(),
    [checkpoints],
  );
  const autoCheckpoints = useMemo(
    () => [...checkpoints].filter(c => c.kind === 'automatic').reverse(),
    [checkpoints],
  );

  const activeCheckpoint = useMemo(
    () => checkpoints.find(c => c.id === activeCheckpointId) ?? null,
    [checkpoints, activeCheckpointId],
  );
  const previousCheckpoint = useMemo(
    () => checkpoints.find(c => c.id === previousCheckpointId) ?? null,
    [checkpoints, previousCheckpointId],
  );

  if (publicMode || !checkpointsEnabledHere()) return null;

  const currentBrowserState = useBrowserStore.getState();
  const currentDsCount = currentBrowserState.datasets.length;
  const currentPanelCount = currentBrowserState.panels.filter(p => p.contentType === 'dataset').length || currentDsCount;
  const currentHasExternal = currentBrowserState.datasets.some(d => (d.paths?.length ?? 0) > 0);
  const storagePct = limits.max_project_bytes > 0
    ? Math.min(100, Math.round((physicalBytes / limits.max_project_bytes) * 100))
    : 0;

  const handleSaveSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newName.trim();
    if (!trimmed) return;
    await saveManual(trimmed, newDesc.trim() || undefined);
  };

  const handleRenameSubmit = async (cpId: string) => {
    const trimmed = editingName.trim();
    if (!trimmed) return;
    const ok = await renameById(cpId, trimmed);
    if (ok) setEditingId(null);
  };

  const handleBranchSubmit = async (cpId: string) => {
    const trimmed = branchName.trim();
    const created = await branchFrom(cpId, { name: trimmed || undefined });
    if (created) {
      setBranchingId(null);
      setBranchName('');
    }
  };

  const handleSaveLimits = async (e: React.FormEvent) => {
    e.preventDefault();
    const ok = await updateLimits({
      max_manual_checkpoints: Number(limitManual),
      max_auto_checkpoints: Number(limitAuto),
      auto_retention_days: Number(limitDays),
      max_project_bytes: Math.max(1, Number(limitMb)) * 1024 * 1024,
    });
    if (ok) setSettingsOpen(false);
  };

  const handleViewRecentSteps = () => {
    closeDrawer();
    const btn = document.querySelector<HTMLButtonElement>('[data-testid="history-timeline-button"]');
    btn?.click();
  };

  return (
    <>
      {/* External multi-window replacement banner */}
      {externalReplaceNotice && createPortal(
        <div
          role="status"
          data-testid="checkpoint-external-replace-banner"
          className="fixed bottom-4 right-4 z-[85] max-w-md rounded-lg border border-blue-200 bg-white p-3 shadow-lg dark:border-blue-500/30 dark:bg-gray-800"
        >
          <div className="flex items-start gap-2">
            <RotateCcw size={15} className="mt-0.5 shrink-0 text-blue-600 dark:text-blue-400" />
            <div className="flex-1 text-[12px] text-slate-700 dark:text-slate-200">
              <div className="font-semibold">Workspace updated from another window</div>
              <div className="mt-0.5 text-slate-600 dark:text-slate-300">
                Switched to <span className="font-medium">{externalReplaceNotice.checkpointName}</span>.
                {externalReplaceNotice.hadLocalChanges && ' Uncheckpointed edits in this window were preserved.'}
                {externalReplaceNotice.preservedLocalSnapshot?.storageWarning && (
                  <span className="mt-0.5 block text-[11px] text-amber-700 dark:text-amber-300">
                    {externalReplaceNotice.preservedLocalSnapshot.storageWarning}
                  </span>
                )}
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-2">
                {externalReplaceNotice.preservedLocalSnapshot && (
                  <button
                    type="button"
                    onClick={() => {
                      void restorePreservedLocalWork();
                    }}
                    className="rounded bg-amber-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-amber-700"
                    data-testid="external-replace-restore-local"
                  >
                    Restore my local edits
                  </button>
                )}
                {externalReplaceNotice.previousCheckpointId && (
                  <button
                    type="button"
                    onClick={() => {
                      const prevId = externalReplaceNotice.previousCheckpointId!;
                      const skipAutoBackup = canSkipCheckpointAutoBackup(useCheckpointStore.getState());
                      dismissExternalReplaceNotice();
                      void restoreById(prevId, { skipAutoBackup });
                    }}
                    className="rounded bg-blue-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-blue-700"
                    data-testid="external-replace-return-previous"
                  >
                    Return to previous
                  </button>
                )}
                <button
                  type="button"
                  onClick={dismissExternalReplaceNotice}
                  className="rounded px-2 py-0.5 text-[11px] text-slate-500 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-white/10"
                >
                  Dismiss
                </button>
              </div>
            </div>
          </div>
        </div>,
        document.body,
      )}

      {/* Automatic safety checkpoint failure confirmation dialog */}
      {autoFailurePrompt && createPortal(
        <div className="fixed inset-0 z-[110] flex items-center justify-center">
          <div className="absolute inset-0 bg-black/45" onClick={() => resolveAutoFailurePrompt(false)} />
          <div
            role="alertdialog"
            aria-modal="true"
            aria-label="Safety checkpoint could not be saved"
            data-testid="auto-checkpoint-failure-dialog"
            className="relative mx-4 w-full max-w-md rounded-lg border border-amber-200 bg-white p-4 shadow-xl dark:border-amber-500/30 dark:bg-gray-800"
          >
            <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Could not save automatic safety checkpoint
            </h2>
            <p className="mt-1.5 text-[12px] text-slate-600 dark:text-slate-300">
              Before you {autoFailurePrompt.actionLabel}, FiberBrowser tried to save an automatic safety checkpoint, but it failed:
            </p>
            <div className="mt-2 rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[12px] text-amber-900 dark:border-amber-500/30 dark:bg-amber-950/40 dark:text-amber-200">
              <div>{autoFailurePrompt.errorMessage}</div>
              {autoFailurePrompt.remediation && (
                <div className="mt-1 text-[11px] text-amber-700 dark:text-amber-300">
                  {autoFailurePrompt.remediation}
                </div>
              )}
            </div>
            <div className="mt-4 flex flex-wrap items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => {
                  resolveAutoFailurePrompt(false);
                  useCheckpointStore.getState().openDrawer();
                }}
                className="rounded border border-line px-2.5 py-1 text-[12px] text-slate-700 hover:bg-slate-50 dark:border-white/15 dark:text-slate-200 dark:hover:bg-white/10"
                data-testid="auto-failure-open-drawer"
              >
                Manage checkpoints
              </button>
              <button
                type="button"
                onClick={() => resolveAutoFailurePrompt(false)}
                className="rounded bg-slate-200 px-3 py-1 text-[12px] font-medium text-slate-700 hover:bg-slate-300 dark:bg-white/10 dark:text-slate-200 dark:hover:bg-white/20"
                data-testid="auto-failure-cancel"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => resolveAutoFailurePrompt(true)}
                className="rounded bg-amber-600 px-3 py-1 text-[12px] font-medium text-white hover:bg-amber-700"
                data-testid="auto-failure-proceed"
              >
                Proceed without protection
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}

      {/* Verification warning toast when drawer is closed */}
      {lastVerificationWarning && !drawerOpen && createPortal(
        <div
          role="alert"
          data-testid="checkpoint-verification-warning-toast"
          className="fixed bottom-14 left-4 z-[86] max-w-md rounded-lg border border-amber-300 bg-amber-50 p-3 shadow-lg dark:border-amber-500/40 dark:bg-amber-950/90"
        >
          <div className="text-[12px] font-semibold text-amber-900 dark:text-amber-100">
            Restore verification incomplete
          </div>
          <div className="mt-0.5 text-[11.5px] text-amber-800 dark:text-amber-200">
            {lastVerificationWarning.message}
          </div>
          <div className="mt-2 flex items-center gap-2">
            {((lastVerificationWarning.isRecovery && Boolean(lastVerificationWarning.expectedDigest)) || lastVerificationWarning.checkpointId) && (
              <button
                type="button"
                disabled={busy !== null}
                onClick={() => {
                  const w = lastVerificationWarning;
                  const skipAutoBackup = canSkipCheckpointAutoBackup(useCheckpointStore.getState());
                  if (w.isRecovery && w.expectedDigest) {
                    void restoreRecoveryByProject(w.projectId ?? undefined, {
                      expectedDigest: w.expectedDigest,
                      expectedUpdatedAt: w.expectedUpdatedAt ?? undefined,
                      skipAutoBackup,
                    });
                  } else if (w.checkpointId) {
                    void restoreById(w.checkpointId, {
                      skipAutoBackup,
                      expectedProjectId: w.projectId ?? undefined,
                    });
                  }
                }}
                className="rounded bg-amber-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-amber-700 disabled:opacity-50"
                data-testid="checkpoint-verification-retry-toast"
              >
                Retry restore
              </button>
            )}
            <button
              type="button"
              onClick={dismissVerificationWarning}
              className="rounded px-2 py-0.5 text-[11px] text-amber-800 hover:bg-amber-100 dark:text-amber-200 dark:hover:bg-white/10"
            >
              Dismiss
            </button>
          </div>
        </div>,
        document.body,
      )}

      {/* Persistent Checkpoints side drawer */}
      {drawerOpen && createPortal(
        <aside
          aria-label="Checkpoints"
          data-testid="checkpoints-drawer"
          className="fixed right-0 top-0 bottom-0 z-[75] flex w-[420px] max-w-[95vw] flex-col border-l border-line bg-white shadow-2xl dark:border-white/10 dark:bg-dark-surface"
        >
          {/* Header */}
          <div className="flex items-center justify-between border-b border-line px-3.5 py-2.5 dark:border-white/10">
            <div className="flex items-center gap-2">
              <h2 className="text-[14px] font-semibold text-slate-900 dark:text-slate-100">Checkpoints</h2>
              <span className="rounded-full bg-slate-100 px-1.5 py-0.5 text-[11px] font-medium text-slate-600 dark:bg-white/10 dark:text-slate-300">
                {checkpoints.length}
              </span>
            </div>
            <div className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => setSettingsOpen(!settingsOpen)}
                className={`rounded p-1 text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:text-slate-400 dark:hover:bg-white/10 ${
                  settingsOpen ? 'bg-slate-100 text-slate-800 dark:bg-white/15 dark:text-slate-100' : ''
                }`}
                title="Checkpoint storage & retention limits"
                aria-label="Checkpoint settings"
                data-testid="checkpoint-settings-toggle"
              >
                <Settings size={14} />
              </button>
              <button
                type="button"
                onClick={closeDrawer}
                className="rounded p-1 text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:text-slate-400 dark:hover:bg-white/10"
                title="Close checkpoints (Esc)"
                aria-label="Close checkpoints"
                data-testid="checkpoints-drawer-close"
              >
                <X size={15} />
              </button>
            </div>
          </div>

          {/* Primary actions row */}
          <div className="flex items-center gap-2 border-b border-line px-3.5 py-2 dark:border-white/10">
            <button
              type="button"
              onClick={openSaveForm}
              disabled={busy !== null}
              className="flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-[12px] font-medium text-white shadow-sm hover:bg-blue-700 disabled:opacity-50"
              title="Save a named checkpoint of the current workspace (Shift+C)"
              data-testid="checkpoint-new-button"
            >
              <Plus size={13} />
              <span>Save checkpoint</span>
            </button>
            <button
              type="button"
              onClick={() => (compareOpen ? closeCompare() : openCompare())}
              disabled={checkpoints.length < 2 || busy !== null}
              className={`rounded-md border px-2.5 py-1.5 text-[12px] font-medium transition-colors disabled:opacity-40 ${
                compareOpen
                  ? 'border-blue-400 bg-blue-50 text-blue-700 dark:border-blue-400/50 dark:bg-blue-900/30 dark:text-blue-200'
                  : 'border-line bg-white text-slate-700 hover:bg-slate-50 dark:border-white/15 dark:bg-white/5 dark:text-slate-200 dark:hover:bg-white/10'
              }`}
              title={checkpoints.length < 2 ? 'Save at least two checkpoints to compare them' : 'Compare two checkpoints'}
              data-testid="checkpoint-compare-toggle"
            >
              Compare
            </button>
            <button
              type="button"
              onClick={handleViewRecentSteps}
              className="ml-auto text-[11px] text-blue-600 hover:underline dark:text-blue-400"
              data-testid="checkpoint-view-history-link"
            >
              View recent steps
            </button>
          </div>

          {/* Busy banner */}
          {busy && (
            <div
              className="flex items-center gap-2 border-b border-blue-200 bg-blue-50 px-3.5 py-2 text-[12px] text-blue-800 dark:border-blue-500/30 dark:bg-blue-950/40 dark:text-blue-200"
              data-testid="checkpoint-busy-banner"
            >
              <span className="h-2 w-2 animate-ping rounded-full bg-blue-500" />
              <span>{busyMessage || 'Working…'}</span>
            </div>
          )}

          {/* Error / structured refusal banner */}
          {error && (
            <div
              role="alert"
              className="border-b border-red-200 bg-red-50 px-3.5 py-2 text-[12px] text-red-800 dark:border-red-500/30 dark:bg-red-950/40 dark:text-red-200"
              data-testid="checkpoint-error-banner"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="font-medium">{error.message}</div>
                <button
                  type="button"
                  onClick={clearError}
                  aria-label="Dismiss error"
                  className="text-red-500 hover:text-red-700"
                >
                  <X size={13} />
                </button>
              </div>
              {error.remediation && (
                <div className="mt-1 text-[11px] text-red-700 dark:text-red-300">
                  {error.remediation}
                </div>
              )}
            </div>
          )}

          {/* Verification failure warning banner */}
          {lastVerificationWarning && (
            <div
              role="alert"
              className="border-b border-amber-200 bg-amber-50 px-3.5 py-2 text-[12px] text-amber-900 dark:border-amber-500/30 dark:bg-amber-950/40 dark:text-amber-200"
              data-testid="checkpoint-verification-warning"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="font-medium">Restore verification incomplete</div>
                <button
                  type="button"
                  onClick={dismissVerificationWarning}
                  aria-label="Dismiss verification warning"
                  className="text-amber-600 hover:text-amber-800 dark:text-amber-300"
                >
                  <X size={13} />
                </button>
              </div>
              <div className="mt-1 text-[11px] text-amber-800 dark:text-amber-300">
                {lastVerificationWarning.message}
              </div>
              {(lastVerificationWarning.isRecovery || lastVerificationWarning.checkpointId) && (
                <div className="mt-1.5 flex items-center gap-2">
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => {
                      const w = lastVerificationWarning;
                      const skipAutoBackup = canSkipCheckpointAutoBackup(useCheckpointStore.getState());
                      if (w.isRecovery) {
                        void restoreRecoveryByProject(w.projectId ?? undefined, {
                          expectedDigest: w.expectedDigest ?? undefined,
                          expectedUpdatedAt: w.expectedUpdatedAt ?? undefined,
                          skipAutoBackup,
                        });
                      } else if (w.checkpointId) {
                        void restoreById(w.checkpointId, {
                          skipAutoBackup,
                          expectedProjectId: w.projectId ?? undefined,
                        });
                      }
                    }}
                    className="rounded bg-amber-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-amber-700 disabled:opacity-50"
                    data-testid="checkpoint-verification-retry"
                  >
                    Retry restore
                  </button>
                </div>
              )}
            </div>
          )}

          {/* Current work status card */}
          <div
            className="border-b border-line bg-slate-50/70 px-3.5 py-2 text-[12px] dark:border-white/10 dark:bg-white/[0.02]"
            data-testid="checkpoint-current-work"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="font-medium text-slate-700 dark:text-slate-200">Current work</span>
              {activeCheckpoint ? (
                verificationFailed ? (
                  <span
                    className="flex items-center gap-1 text-[11px] text-amber-700 dark:text-amber-300"
                    data-testid="checkpoint-verification-incomplete-badge"
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                    Verification incomplete
                  </span>
                ) : dirtySinceCheckpoint ? (
                  <span className="flex items-center gap-1 text-[11px] text-amber-700 dark:text-amber-300">
                    <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                    {changeCountSinceCheckpoint > 0
                      ? `${changeCountSinceCheckpoint} change${changeCountSinceCheckpoint === 1 ? '' : 's'} since restore`
                      : 'Modified'}
                  </span>
                ) : (
                  <span className="text-[11px] text-teal-700 dark:text-teal-300">Matches checkpoint</span>
                )
              ) : (
                <span className="text-[11px] text-slate-500 dark:text-slate-400">Unsaved working state</span>
              )}
            </div>
            <div className="mt-0.5 truncate text-[11px] text-slate-500 dark:text-slate-400">
              {activeCheckpoint ? `Based on ${activeCheckpoint.name}` : 'Save a checkpoint to switch back anytime'}
            </div>
            {previousCheckpoint && previousCheckpoint.id !== activeCheckpointId && (
              <button
                type="button"
                onClick={() => void restoreById(previousCheckpoint.id, {
                  skipAutoBackup: canSkipCheckpointAutoBackup(useCheckpointStore.getState()),
                })}
                disabled={busy !== null}
                className="mt-1.5 inline-flex items-center gap-1 rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50 dark:border-blue-500/30 dark:bg-blue-950/30 dark:text-blue-300"
                data-testid="checkpoint-return-previous-button"
              >
                <RotateCcw size={11} />
                <span>Return to previous experiment</span>
              </button>
            )}
          </div>

          {/* Inline Save Checkpoint form */}
          {createFormOpen && (
            <form
              onSubmit={e => void handleSaveSubmit(e)}
              className="flex flex-col gap-2 border-b border-line bg-blue-50/40 px-3.5 py-3 dark:border-white/10 dark:bg-blue-950/20"
              data-testid="checkpoint-create-form"
            >
              <div className="text-[12px] font-semibold text-slate-800 dark:text-slate-100">
                Save checkpoint
              </div>
              <input
                ref={nameInputRef}
                type="text"
                value={newName}
                onChange={e => setNewName(e.target.value)}
                placeholder="Checkpoint name"
                required
                className="rounded border border-line bg-white px-2 py-1 text-[12px] text-slate-900 dark:border-white/15 dark:bg-dark-bg dark:text-slate-100"
                data-testid="checkpoint-name-input"
              />
              <input
                type="text"
                value={newDesc}
                onChange={e => setNewDesc(e.target.value)}
                placeholder="Optional note or description"
                className="rounded border border-line bg-white px-2 py-1 text-[11px] text-slate-700 dark:border-white/15 dark:bg-dark-bg dark:text-slate-200"
                data-testid="checkpoint-description-input"
              />
              <div className="text-[11px] text-slate-500 dark:text-slate-400">
                {currentDsCount} dataset{currentDsCount === 1 ? '' : 's'} · {currentPanelCount} panel{currentPanelCount === 1 ? '' : 's'}
                {currentHasExternal ? ' · references external local files' : ''}
              </div>
              <div className="flex items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={closeSaveForm}
                  disabled={busy !== null}
                  className="rounded px-2.5 py-1 text-[12px] text-slate-600 hover:bg-slate-200/60 dark:text-slate-300 dark:hover:bg-white/10"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={busy !== null || !newName.trim()}
                  className="rounded bg-blue-600 px-3 py-1 text-[12px] font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                  data-testid="checkpoint-save-submit"
                >
                  {busy === 'saving' ? 'Saving…' : 'Save'}
                </button>
              </div>
            </form>
          )}

          {/* Settings Panel */}
          {settingsOpen && (
            <form
              onSubmit={e => void handleSaveLimits(e)}
              className="flex flex-col gap-2 border-b border-line bg-slate-50 px-3.5 py-3 text-[12px] dark:border-white/10 dark:bg-white/[0.03]"
              data-testid="checkpoint-settings-panel"
            >
              <div className="font-semibold text-slate-800 dark:text-slate-100">Project storage limits</div>
              <div className="grid grid-cols-2 gap-2 text-[11px]">
                <label className="flex flex-col gap-0.5 text-slate-600 dark:text-slate-300">
                  <span>Manual checkpoint limit</span>
                  <input
                    type="number"
                    min={1}
                    max={500}
                    value={limitManual}
                    onChange={e => setLimitManual(Number(e.target.value))}
                    className="rounded border border-line bg-white px-2 py-1 text-[12px] dark:border-white/15 dark:bg-dark-bg"
                    data-testid="checkpoint-limit-manual"
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-slate-600 dark:text-slate-300">
                  <span>Automatic checkpoint limit</span>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    value={limitAuto}
                    onChange={e => setLimitAuto(Number(e.target.value))}
                    className="rounded border border-line bg-white px-2 py-1 text-[12px] dark:border-white/15 dark:bg-dark-bg"
                    data-testid="checkpoint-limit-auto"
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-slate-600 dark:text-slate-300">
                  <span>Auto retention (days)</span>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={limitDays}
                    onChange={e => setLimitDays(Number(e.target.value))}
                    className="rounded border border-line bg-white px-2 py-1 text-[12px] dark:border-white/15 dark:bg-dark-bg"
                    data-testid="checkpoint-limit-days"
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-slate-600 dark:text-slate-300">
                  <span>Max project storage (MB)</span>
                  <input
                    type="number"
                    min={1}
                    max={102400}
                    value={limitMb}
                    onChange={e => setLimitMb(Number(e.target.value))}
                    className="rounded border border-line bg-white px-2 py-1 text-[12px] dark:border-white/15 dark:bg-dark-bg"
                    data-testid="checkpoint-limit-mb"
                  />
                </label>
              </div>
              <div className="flex items-center justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => setSettingsOpen(false)}
                  className="rounded px-2.5 py-1 text-[11px] text-slate-600 hover:bg-slate-200/60 dark:text-slate-300"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={busy !== null}
                  className="rounded bg-blue-600 px-3 py-1 text-[11px] font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                  data-testid="checkpoint-limits-save"
                >
                  Save limits
                </button>
              </div>
            </form>
          )}

          {/* Comparison panel */}
          {compareOpen && checkpoints.length >= 2 && (
            <CheckpointCompare
              checkpoints={checkpoints}
              projectId={projectId}
              leftId={compareLeftId}
              rightId={compareRightId}
              comparison={comparison}
              comparisonProjectId={comparisonProjectId}
              comparing={comparing}
              onChangePair={setComparePair}
              onClose={closeCompare}
            />
          )}

          {/* Scrollable checkpoint lists */}
          <div className="flex-1 overflow-y-auto px-3.5 py-3 space-y-4">
            {/* Manual checkpoints */}
            <section data-testid="checkpoints-manual-list">
              <div className="mb-2 flex items-center justify-between">
                <span className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                  Saved ({manualCheckpoints.length})
                </span>
                {loading && <span className="text-[11px] text-slate-400">Refreshing…</span>}
              </div>
              {manualCheckpoints.length === 0 ? (
                <div className="rounded-md border border-dashed border-line px-3 py-5 text-center text-[12px] text-slate-500 dark:border-white/10 dark:text-slate-400">
                  No saved checkpoints yet. Press <kbd className="rounded border px-1 py-0.5 text-[10px]">Shift+C</kbd> or click <strong>Save checkpoint</strong> to capture your experiment.
                </div>
              ) : (
                <div className="space-y-2.5">
                  {manualCheckpoints.map(cp => (
                    <CheckpointCard
                      key={cp.id}
                      cp={cp}
                      allCheckpoints={checkpoints}
                      isActive={cp.id === activeCheckpointId}
                      busy={busy !== null}
                      isEditing={editingId === cp.id}
                      editingName={editingName}
                      onEditingNameChange={setEditingName}
                      onStartRename={() => { setEditingId(cp.id); setEditingName(cp.name); }}
                      onCancelRename={() => setEditingId(null)}
                      onSubmitRename={() => void handleRenameSubmit(cp.id)}
                      isBranching={branchingId === cp.id}
                      branchName={branchName}
                      onBranchNameChange={setBranchName}
                      onStartBranch={() => { setBranchingId(cp.id); setBranchName(`Branch of ${cp.name}`); }}
                      onCancelBranch={() => setBranchingId(null)}
                      onSubmitBranch={() => void handleBranchSubmit(cp.id)}
                      onRestore={() => void restoreById(cp.id)}
                      onTogglePin={() => void togglePin(cp.id, !cp.pinned)}
                      onCompare={() => openCompare(activeCheckpointId && activeCheckpointId !== cp.id ? activeCheckpointId : undefined, cp.id)}
                      onDelete={() => void deleteById(cp.id)}
                      canCompare={checkpoints.length >= 2}
                    />
                  ))}
                </div>
              )}
            </section>

            {/* Automatic safety checkpoints */}
            <section data-testid="checkpoints-auto-section">
              <button
                type="button"
                onClick={() => setAutoSectionOpen(v => !v)}
                className="flex w-full items-center gap-1.5 py-1 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200"
                aria-expanded={autoSectionOpen}
                data-testid="checkpoints-auto-toggle"
              >
                {autoSectionOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                <span>Automatic checkpoints ({autoCheckpoints.length})</span>
              </button>
              {autoSectionOpen && (
                <div className="mt-1.5 space-y-2">
                  {autoCheckpoints.length === 0 ? (
                    <div className="rounded border border-dashed border-line px-3 py-3 text-[11px] text-slate-400 dark:border-white/10">
                      Automatic safety checkpoints are saved before destructive actions (replacing a session, changing reference, merging datasets, replacing clustering, or restoring another checkpoint).
                    </div>
                  ) : (
                    autoCheckpoints.map(cp => (
                      <CheckpointCard
                        key={cp.id}
                        cp={cp}
                        allCheckpoints={checkpoints}
                        isActive={cp.id === activeCheckpointId}
                        busy={busy !== null}
                        retentionDays={limits.auto_retention_days}
                        isEditing={editingId === cp.id}
                        editingName={editingName}
                        onEditingNameChange={setEditingName}
                        onStartRename={() => { setEditingId(cp.id); setEditingName(cp.name); }}
                        onCancelRename={() => setEditingId(null)}
                        onSubmitRename={() => void handleRenameSubmit(cp.id)}
                        isBranching={branchingId === cp.id}
                        branchName={branchName}
                        onBranchNameChange={setBranchName}
                        onStartBranch={() => { setBranchingId(cp.id); setBranchName(`Branch of ${cp.name}`); }}
                        onCancelBranch={() => setBranchingId(null)}
                        onSubmitBranch={() => void handleBranchSubmit(cp.id)}
                        onRestore={() => void restoreById(cp.id)}
                        onTogglePin={() => void togglePin(cp.id, !cp.pinned)}
                        onCompare={() => openCompare(activeCheckpointId && activeCheckpointId !== cp.id ? activeCheckpointId : undefined, cp.id)}
                        onDelete={() => void deleteById(cp.id)}
                        canCompare={checkpoints.length >= 2}
                      />
                    ))
                  )}
                </div>
              )}
            </section>
          </div>

          {/* Footer: storage usage & limits */}
          <div
            className="border-t border-line bg-slate-50/70 px-3.5 py-2 text-[11px] text-slate-600 dark:border-white/10 dark:bg-white/[0.02] dark:text-slate-400"
            data-testid="checkpoint-storage-footer"
          >
            <div className="flex items-center justify-between gap-2">
              <span>
                {formatBytesCompact(physicalBytes)} / {formatBytesCompact(limits.max_project_bytes)} used
              </span>
              <span>
                {manualCheckpoints.length}/{limits.max_manual_checkpoints} manual · {autoCheckpoints.length}/{limits.max_auto_checkpoints} auto
              </span>
            </div>
            <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-white/10">
              <div
                className={`h-full transition-all ${storagePct >= 85 ? 'bg-amber-500' : 'bg-blue-500'}`}
                style={{ width: `${Math.max(storagePct, physicalBytes > 0 ? 2 : 0)}%` }}
              />
            </div>
          </div>
        </aside>,
        document.body,
      )}
    </>
  );
}

interface CheckpointCardProps {
  cp: CheckpointRecord;
  allCheckpoints: CheckpointRecord[];
  isActive: boolean;
  busy: boolean;
  retentionDays?: number;
  isEditing: boolean;
  editingName: string;
  onEditingNameChange: (v: string) => void;
  onStartRename: () => void;
  onCancelRename: () => void;
  onSubmitRename: () => void;
  isBranching: boolean;
  branchName: string;
  onBranchNameChange: (v: string) => void;
  onStartBranch: () => void;
  onCancelBranch: () => void;
  onSubmitBranch: () => void;
  onRestore: () => void;
  onTogglePin: () => void;
  onCompare: () => void;
  onDelete: () => void;
  canCompare: boolean;
}

function CheckpointCard({
  cp,
  allCheckpoints,
  isActive,
  busy,
  retentionDays,
  isEditing,
  editingName,
  onEditingNameChange,
  onStartRename,
  onCancelRename,
  onSubmitRename,
  isBranching,
  branchName,
  onBranchNameChange,
  onStartBranch,
  onCancelBranch,
  onSubmitBranch,
  onRestore,
  onTogglePin,
  onCompare,
  onDelete,
  canCompare,
}: CheckpointCardProps) {
  const [thumbFailed, setThumbFailed] = useState(false);
  const parentName = parentCheckpointName(cp, allCheckpoints);
  const summaryLine = formatCheckpointSummary(cp.summary);
  const datasets = Array.isArray(cp.summary?.datasets) ? cp.summary.datasets : [];

  return (
    <div
      data-testid={`checkpoint-item-${cp.id}`}
      data-checkpoint-kind={cp.kind}
      className={`rounded-lg border p-2.5 transition-colors ${
        isActive
          ? 'border-blue-400 bg-blue-50/40 dark:border-blue-400/50 dark:bg-blue-950/20'
          : 'border-line bg-white hover:border-slate-300 dark:border-white/10 dark:bg-white/[0.02] dark:hover:border-white/20'
      }`}
    >
      <div className="flex gap-2.5">
        {/* Preview thumbnail or crisp dataset color preview */}
        <div
          className="h-14 w-20 shrink-0 overflow-hidden rounded border border-line bg-slate-50 dark:border-white/10 dark:bg-dark-bg"
          data-testid={`checkpoint-preview-${cp.id}`}
        >
          {cp.thumbnail_ref && !thumbFailed ? (
            <img
              src={checkpointThumbnailUrl(cp.id, cp.thumbnail_ref, cp.project_id)}
              alt={`Preview of ${cp.name}`}
              onError={() => setThumbFailed(true)}
              className="h-full w-full object-cover"
            />
          ) : (
            <div className="flex h-full w-full flex-col justify-between p-1.5">
              <div className="flex flex-wrap gap-0.5">
                {(datasets.length > 0 ? datasets.slice(0, 4) : [{ id: 'empty', label: '', color: '#94a3b8' }]).map((d, idx) => (
                  <span
                    key={`${d.id}-${idx}`}
                    className="h-1.5 flex-1 rounded-sm"
                    style={{ backgroundColor: d.color || '#3b82f6' }}
                  />
                ))}
              </div>
              <div className="truncate font-mono text-[9px] text-slate-400">
                {cp.summary?.locus || cp.summary?.genome || 'workspace'}
              </div>
            </div>
          )}
        </div>

        {/* Metadata */}
        <div className="min-w-0 flex-1">
          {isEditing ? (
            <div className="flex items-center gap-1">
              <input
                type="text"
                value={editingName}
                onChange={e => onEditingNameChange(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') onSubmitRename();
                  if (e.key === 'Escape') onCancelRename();
                }}
                autoFocus
                className="min-w-0 flex-1 rounded border border-blue-400 bg-white px-1.5 py-0.5 text-[12px] text-slate-900 dark:bg-dark-bg dark:text-slate-100"
                data-testid="checkpoint-rename-input"
              />
              <button
                type="button"
                onClick={onSubmitRename}
                disabled={busy || !editingName.trim()}
                className="rounded bg-blue-600 p-1 text-white hover:bg-blue-700 disabled:opacity-50"
                title="Save name"
                data-testid="checkpoint-rename-confirm"
              >
                <Check size={12} />
              </button>
              <button
                type="button"
                onClick={onCancelRename}
                className="rounded p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-white/10"
                title="Cancel"
              >
                <X size={12} />
              </button>
            </div>
          ) : (
            <div className="flex items-start justify-between gap-1">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1">
                  <span className="truncate text-[12.5px] font-semibold text-slate-900 dark:text-slate-100" title={cp.name}>
                    {cp.name}
                  </span>
                  {isActive && (
                    <span className="rounded bg-blue-100 px-1 py-0.2 text-[10px] font-semibold text-blue-700 dark:bg-blue-500/20 dark:text-blue-200">
                      Active
                    </span>
                  )}
                  {cp.pinned && (
                    <span
                      className="rounded bg-amber-100 px-1 py-0.2 text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-200"
                      data-testid={`checkpoint-pinned-badge-${cp.id}`}
                    >
                      Pinned
                    </span>
                  )}
                </div>
                <div className="mt-0.5 flex flex-wrap items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400">
                  <span title={cp.created_at}>{formatCheckpointTime(cp.created_at)}</span>
                  {parentName && <span className="truncate">· from {parentName}</span>}
                  {cp.kind === 'automatic' && !cp.pinned && retentionDays && (
                    <span>· kept {retentionDays}d</span>
                  )}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  onClick={onTogglePin}
                  disabled={busy}
                  title={cp.pinned ? 'Unpin checkpoint' : 'Pin checkpoint (protect from cleanup)'}
                  aria-label={cp.pinned ? 'Unpin checkpoint' : 'Pin checkpoint'}
                  data-testid={`checkpoint-pin-${cp.id}`}
                  className={`rounded p-1 transition-colors ${
                    cp.pinned
                      ? 'text-amber-600 hover:bg-amber-100/70 dark:text-amber-300 dark:hover:bg-amber-500/20'
                      : 'text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-white/10 dark:hover:text-slate-200'
                  }`}
                >
                  <svg width="12" height="12" viewBox="0 0 24 24" fill={cp.pinned ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M12 17v5" />
                    <path d="M9 10.76a2 2 0 01-1.11 1.79l-1.78.9A2 2 0 005 15.24V16a1 1 0 001 1h12a1 1 0 001-1v-.76a2 2 0 00-1.11-1.79l-1.78-.9A2 2 0 0115 10.76V7a1 1 0 011-1 2 2 0 000-4H8a2 2 0 000 4 1 1 0 011 1z" />
                  </svg>
                </button>
                <button
                  type="button"
                  onClick={onStartRename}
                  disabled={busy}
                  title="Rename checkpoint"
                  aria-label="Rename checkpoint"
                  data-testid={`checkpoint-rename-${cp.id}`}
                  className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-white/10 dark:hover:text-slate-200"
                >
                  <Pencil size={12} />
                </button>
                {canCompare && (
                  <button
                    type="button"
                    onClick={onCompare}
                    disabled={busy}
                    title="Compare with another checkpoint"
                    aria-label="Compare checkpoint"
                    data-testid={`checkpoint-compare-${cp.id}`}
                    className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-white/10 dark:hover:text-slate-200"
                  >
                    <Copy size={12} />
                  </button>
                )}
                <button
                  type="button"
                  onClick={onDelete}
                  disabled={busy}
                  title="Delete checkpoint"
                  aria-label="Delete checkpoint"
                  data-testid={`checkpoint-delete-${cp.id}`}
                  className="rounded p-1 text-slate-400 hover:bg-red-50 hover:text-red-600 dark:hover:bg-red-950/40 dark:hover:text-red-300"
                >
                  <Trash size={12} />
                </button>
              </div>
            </div>
          )}

          {/* Summary & locus */}
          <div
            className="mt-1 text-[11px] text-slate-600 dark:text-slate-300"
            data-testid={`checkpoint-summary-${cp.id}`}
          >
            {summaryLine}
          </div>
          {(cp.summary?.locus || cp.summary?.genome) && (
            <div className="mt-0.5 truncate font-mono text-[10.5px] text-slate-400 dark:text-slate-500">
              {[cp.summary.genome, cp.summary.locus].filter(Boolean).join(' · ')}
            </div>
          )}
          {cp.description && (
            <div className="mt-0.5 line-clamp-2 text-[11px] text-slate-500 dark:text-slate-400">
              {cp.description}
            </div>
          )}
        </div>
      </div>

      {/* Inline Branch form */}
      {isBranching ? (
        <div className="mt-2 flex items-center gap-1.5 border-t border-line/60 pt-2 dark:border-white/10">
          <input
            type="text"
            value={branchName}
            onChange={e => onBranchNameChange(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter') onSubmitBranch();
              if (e.key === 'Escape') onCancelBranch();
            }}
            autoFocus
            placeholder="New branch name"
            className="min-w-0 flex-1 rounded border border-blue-400 bg-white px-2 py-0.5 text-[11.5px] text-slate-900 dark:bg-dark-bg dark:text-slate-100"
            data-testid="checkpoint-branch-input"
          />
          <button
            type="button"
            onClick={onSubmitBranch}
            disabled={busy}
            className="rounded bg-blue-600 px-2.5 py-0.5 text-[11px] font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            data-testid="checkpoint-branch-confirm"
          >
            Create branch
          </button>
          <button
            type="button"
            onClick={onCancelBranch}
            className="rounded px-1.5 py-0.5 text-[11px] text-slate-500 hover:bg-slate-100 dark:hover:bg-white/10"
          >
            Cancel
          </button>
        </div>
      ) : (
        <div className="mt-2 flex items-center gap-1.5 border-t border-line/60 pt-2 dark:border-white/10">
          <button
            type="button"
            onClick={onRestore}
            disabled={busy}
            className="rounded border border-blue-200 bg-blue-50 px-2.5 py-0.5 text-[11.5px] font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50 dark:border-blue-500/30 dark:bg-blue-950/30 dark:text-blue-200 dark:hover:bg-blue-900/40"
            data-testid={`checkpoint-restore-${cp.id}`}
          >
            Restore
          </button>
          <button
            type="button"
            onClick={onStartBranch}
            disabled={busy}
            className="rounded border border-line bg-white px-2.5 py-0.5 text-[11.5px] font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 dark:border-white/15 dark:bg-white/5 dark:text-slate-200 dark:hover:bg-white/10"
            data-testid={`checkpoint-branch-${cp.id}`}
          >
            Branch from
          </button>
          <span className="ml-auto text-[10.5px] text-slate-400">
            {formatBytesCompact(cp.stored_bytes)}
          </span>
        </div>
      )}
    </div>
  );
}
