/**
 * Toolbar button placed next to Undo/Redo showing the checkpoint count badge
 * and opening the Checkpoints drawer (accessible from Browser, Plots, and Hub).
 */
import { useCheckpointStore } from '../../stores/checkpointStore';
import { useBrowserStore } from '../../stores/browserStore';
import { useCompactChrome } from '../../components/controls/NavBar';
import { checkpointsEnabledHere } from './summary';

export function CheckpointToolbarButton() {
  const publicMode = useBrowserStore(s => s.publicMode);
  const drawerOpen = useCheckpointStore(s => s.drawerOpen);
  const toggleDrawer = useCheckpointStore(s => s.toggleDrawer);
  const count = useCheckpointStore(s => s.checkpoints.length);
  const activeId = useCheckpointStore(s => s.activeCheckpointId);
  const dirty = useCheckpointStore(s => s.dirtySinceCheckpoint);
  const busy = useCheckpointStore(s => s.busy);
  const compact = useCompactChrome();

  if (publicMode || !checkpointsEnabledHere()) return null;

  const isDirty = Boolean(activeId && dirty);

  return (
    <button
      type="button"
      onClick={toggleDrawer}
      aria-expanded={drawerOpen}
      aria-label={`Checkpoints (${count})`}
      title={`Checkpoints (${count}) — C to open, Shift+C to save`}
      data-testid="checkpoints-toolbar-button"
      className={`ml-1 flex h-[30px] shrink-0 items-center gap-1.5 rounded-fb border border-line bg-white px-2 text-[12px] font-medium text-slate-700 shadow-chip transition-colors hover:bg-surface-sunken hover:text-slate-900 dark:border-white/10 dark:bg-white/[0.06] dark:text-slate-200 dark:shadow-none dark:hover:bg-white/10 ${
        drawerOpen ? '!border-blue-400 !bg-blue-50/70 !text-blue-700 dark:!border-blue-400/50 dark:!bg-blue-900/30 dark:!text-blue-200' : ''
      }`}
    >
      <svg
        width="13"
        height="13"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
        className={busy ? 'animate-pulse text-blue-500' : ''}
      >
        <polygon points="12 2 22 12 12 22 2 12 12 2" />
        <circle cx="12" cy="12" r="2.5" fill="currentColor" stroke="none" />
      </svg>
      {!compact && <span className="hidden sm:inline">Checkpoints</span>}
      <span
        data-testid="checkpoints-count-badge"
        className={`inline-flex min-w-[18px] items-center justify-center rounded-full px-1 text-[11px] font-semibold leading-[16px] ${
          count > 0
            ? 'bg-slate-100 text-slate-700 dark:bg-white/15 dark:text-slate-100'
            : 'bg-slate-100/70 text-slate-400 dark:bg-white/5 dark:text-slate-500'
        }`}
      >
        {count}
      </span>
      {isDirty && (
        <span
          className="h-1.5 w-1.5 rounded-full bg-amber-500"
          title="Unsaved changes since last restored checkpoint"
          aria-label="Unsaved changes"
        />
      )}
    </button>
  );
}
