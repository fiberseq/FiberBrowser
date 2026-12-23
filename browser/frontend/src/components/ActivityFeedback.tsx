/**
 * Loading feedback (3.1.5 + server progress visibility; stores/activityStore.ts).
 * PanelBusy: a dataset panel's thin progress bar (determinate when server reports
 * done/total, else indeterminate) and short label ("Loading reads… 12,400 / 36,915",
 * "Waiting for another job…", "Clustering 2 panels… fit 3/8", or "Still working
 * (server busy: …)" after 10 s without progress), its content dimmed slightly (kept,
 * never blanked), and a refill that cannot run says why.
 * ToolbarActivity: the toolbar's dot naming the running work, listing every job on
 * hover (including server work started outside this page). Nothing shows for work
 * under 250 ms, in a figure render or while a figure is captured.
 */
import { useEffect, useState, type RefObject } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../stores/browserStore';
import { usePanelActivity, useVisibleActivities } from '../hooks/useActivities';
import {
  activityDisplayText,
  useActivityStore,
  type Activity,
} from '../stores/activityStore';
import { refillSkipReason } from '../features/clusterRefill/useClusterRefill';
import { panelTargetLabel } from '../utils/clusterTargets';

function renderMode(): boolean {
  return typeof window !== 'undefined' && !!(window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE;
}

/** Feedback is chrome: never in a figure. */
function useFeedbackShown(): boolean {
  const exporting = useBrowserStore(s => s.exportInProgress);
  return !exporting && !renderMode();
}

export function PanelBusy({ stateKey, bodyRef }: { stateKey: string; bodyRef: RefObject<HTMLDivElement> }) {
  const shown = useFeedbackShown();
  const activity = usePanelActivity(stateKey);
  const skipped = useBrowserStore(s => refillSkipReason(s, stateKey));
  const serverActivities = useActivityStore(s => s.serverActivities);
  const busy = shown && !!activity;
  const [, setTick] = useState(0);
  // Tick every second while busy so the >10 s stall notice appears automatically.
  useEffect(() => {
    if (!busy) return;
    const t = setInterval(() => setTick(n => n + 1), 1000);
    return () => clearInterval(t);
  }, [busy]);
  useEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    if (busy) el.dataset.busy = '1';
    else delete el.dataset.busy;
  }, [busy, bodyRef]);
  useEffect(() => () => { if (bodyRef.current) delete bodyRef.current.dataset.busy; }, [bodyRef]);
  if (!shown || (!activity && !skipped)) return null;
  const at = Date.now();
  const displayLabel = activity ? activityDisplayText(activity, serverActivities, at) : '';
  const pct = activity?.progress?.total && activity.progress.total > 0
    ? Math.max(2, Math.min(100, Math.round((activity.progress.done / activity.progress.total) * 100)))
    : null;
  return (
    <div style={{ position: 'relative', height: 0, flexShrink: 0 }} data-testid="panel-feedback" data-panel-key={stateKey}>
      {activity && (pct != null ? (
        <div className="fb-busy-bar fb-busy-bar--determinate" aria-hidden="true">
          <div className="fb-busy-bar-fill" style={{ width: `${pct}%` }} />
        </div>
      ) : (
        <div className="fb-busy-bar" aria-hidden="true" />
      ))}
      <div className="pointer-events-none absolute right-1.5 top-1 z-20 flex flex-col items-end gap-0.5">
        {activity && (
          <span
            role="status"
            aria-live="polite"
            data-testid="panel-busy"
            data-activity-label={activity.label}
            data-activity-phase={activity.phase ?? undefined}
            data-activity-waiting={activity.waitingOnLock ? '1' : undefined}
            className="inline-flex max-w-[24rem] items-center gap-1 truncate rounded bg-white/90 px-1.5 py-0.5 text-[11px] text-ink-secondary shadow-sm ring-1 ring-black/5 dark:bg-gray-800/90 dark:text-gray-200"
          >
            <span className={`h-1.5 w-1.5 shrink-0 animate-pulse rounded-full motion-reduce:animate-none ${activity.waitingOnLock ? 'bg-amber-500' : 'bg-blue-500'}`} aria-hidden="true" />
            {displayLabel}
          </span>
        )}
        {skipped && (
          <span data-testid="panel-refill-note" title={`Fill from all reads: ${skipped}`}
            className="max-w-[22rem] truncate rounded bg-amber-50/95 px-1.5 py-0.5 text-[11px] text-amber-800 ring-1 ring-amber-300/60 dark:bg-amber-500/15 dark:text-amber-200">
            {skipped.charAt(0).toUpperCase() + skipped.slice(1)}
          </span>
        )}
      </div>
    </div>
  );
}

function elapsed(a: Activity, at: number): string {
  const s = Math.max(0, Math.round((at - a.startedAt) / 1000));
  return s < 1 ? '' : s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
}

/** Toolbar mirrors the old status line already names ("Clustering...", "Scanning peaks...", "Reopening …"). */
const LEGACY_IDS = new Set(['f:clustering', 'j:scan', 'm:reopen']);

function matchesLegacy(j: Activity, legacy: string | null): boolean {
  if (!legacy) return false;
  if (LEGACY_IDS.has(j.id)) return true;
  if (legacy.startsWith('Clustering') && j.serverKind === 'cluster_fit') return true;
  if (legacy.startsWith('Scanning peaks') && j.serverKind === 'scan_peaks') return true;
  return false;
}

/**
 * The toolbar's activity feedback, in two parts. The dot (out of the toolbar row so the toolbar never jumps)
 * lists every running job on hover. The label floats under the toolbar's right edge, as the old status did, and
 * takes no clicks.
 */
export function ToolbarActivity({ legacy }: { legacy: string | null }) {
  const shown = useFeedbackShown();
  // One entry per name where a request duplicates a labelled state ("Clustering…" and its request).
  const all = useVisibleActivities();
  const serverActivities = useActivityStore(s => s.serverActivities);
  const jobs = all.filter((a, i) => a.scope?.length || a.source === 'server' || !all.some((b, j) => j !== i && b.label === a.label && (b.scope?.length || b.source === 'server' || j < i)));
  const panelNames = useBrowserStore(useShallow(s => Object.fromEntries(s.panels
    .filter(p => p.contentType === 'dataset' && p.datasetId)
    .map(p => [p.stateKey ?? p.datasetId!, panelTargetLabel(s, p).short]))));
  const [open, setOpen] = useState(false);
  const [, setTick] = useState(0);
  const busy = shown && (jobs.length > 0 || !!legacy);
  // Elapsed times and >10 s stall notices tick while busy (or list open).
  useEffect(() => {
    if (!busy || (!open && !jobs.length)) return;
    const t = setInterval(() => setTick(n => n + 1), 1000);
    return () => clearInterval(t);
  }, [busy, open, jobs.length]);
  const others = legacy ? jobs.filter(j => !matchesLegacy(j, legacy)) : jobs.slice(1);
  const at = Date.now();
  return (<>
    <span
      data-testid="activity-indicator"
      // Out of the toolbar's row (3.1.5): in its right padding beside the first row, so showing it never makes the
      // toolbar wrap (taking space in the row made the toolbar wrap and the whole browser jump) or covers a control.
      // No z-index of its own: its hover list stays above the floating status label.
      className="absolute right-0 top-1.5 inline-flex h-6 w-1.5 cursor-default items-center justify-center rounded-full"
      style={{ visibility: busy ? 'visible' : 'hidden' }}
      onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}
      onFocus={() => setOpen(true)} onBlur={() => setOpen(false)} tabIndex={busy ? 0 : -1}
      aria-label={busy ? `Working: ${jobs.map(j => activityDisplayText(j, serverActivities, at)).join('; ') || legacy}` : undefined}
      title={busy && !jobs.length ? legacy ?? undefined : undefined}
    >
      <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-blue-500 motion-reduce:animate-none" aria-hidden="true" />
      {busy && open && jobs.length > 0 && (
        <span role="list" data-testid="activity-list"
          className="absolute right-0 top-full z-[60] mt-1 flex min-w-[16rem] max-w-[30rem] flex-col gap-0.5 rounded border border-line bg-white/95 p-1.5 text-left text-[11px] text-ink shadow-md dark:bg-gray-800/95 dark:text-gray-100">
          {jobs.slice(0, 12).map(j => (
            <span role="listitem" key={j.id} data-testid="activity-list-item" className="flex items-center gap-2 whitespace-nowrap">
              <span className={`h-1.5 w-1.5 shrink-0 animate-pulse rounded-full motion-reduce:animate-none ${j.waitingOnLock ? 'bg-amber-500' : 'bg-blue-500'}`} aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate">{activityDisplayText(j, serverActivities, at)}</span>
              {j.scope?.length ? <span className="max-w-[9rem] truncate text-ink-muted">{j.scope.map(k => panelNames[k] ?? k).join(', ')}</span> : null}
              <span className="shrink-0 tabular-nums text-ink-faint">{elapsed(j, at)}</span>
            </span>
          ))}
          {jobs.length > 12 && <span className="text-ink-faint">and {jobs.length - 12} more</span>}
        </span>
      )}
    </span>
    {busy && (
      <span
        className="pointer-events-none absolute right-2 top-full z-50 mt-1 hidden max-w-[18rem] items-center whitespace-nowrap rounded bg-white/90 px-2 py-0.5 text-xs text-tool-400 shadow-sm sm:inline-flex dark:bg-gray-800/90"
        data-testid="activity-status"
      >
        {/* The status the toolbar always named (tests and users wait for it to clear). */}
        {legacy ? <span data-testid="nav-status" className="min-w-0 truncate animate-pulse">{legacy}</span>
          : <span data-testid="activity-indicator-label" className="min-w-0 truncate">{activityDisplayText(jobs[0], serverActivities, at)}</span>}
        {others.length > 0 && <span className="ml-1 shrink-0 text-ink-faint" data-testid="activity-indicator-more">+{others.length}</span>}
      </span>
    )}
  </>);
}
