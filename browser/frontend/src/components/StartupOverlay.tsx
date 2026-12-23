/**
 * Startup loading overlay: shown while initial datasets, reference genome, and
 * initial view position hydrate from the server ("Opening Sample A… reading
 * index", with live elapsed time and progress), instead of an empty browser or
 * "No reads in this view". On a real network/fetch failure, offers a Retry button.
 */
import { useEffect, useState } from 'react';
import {
  ACTIVITY_DELAY_MS,
  activityText,
  stallStatusText,
  useActivityStore,
} from '../stores/activityStore';
import { useBrowserStore } from '../stores/browserStore';
import { useStartupStore } from '../stores/startupStore';

function formatElapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return `${s} s`;
  return `${Math.floor(s / 60)} min ${s % 60} s`;
}

export function StartupOverlay() {
  const hydrating = useStartupStore(s => s.hydrating);
  const datasetLabels = useStartupStore(s => s.datasetLabels);
  const startedAt = useStartupStore(s => s.startedAt);
  const error = useStartupStore(s => s.error);
  const retryStartup = useStartupStore(s => s.retryStartup);

  const exporting = useBrowserStore(s => s.exportInProgress);
  const datasetsCount = useBrowserStore(s => s.datasets.length);
  const serverActivities = useActivityStore(s => s.serverActivities);
  const activities = useActivityStore(s => s.activities);

  const [now, setNow] = useState(() => Date.now());
  const renderMode = typeof window !== 'undefined' && !!(window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE;

  // Reveal after ACTIVITY_DELAY_MS while hydrating so fast standalone startups never flicker.
  const waitingReveal = hydrating && startedAt != null && now - startedAt < ACTIVITY_DELAY_MS;
  useEffect(() => {
    if (!waitingReveal || startedAt == null) return;
    const wait = Math.max(10, startedAt + ACTIVITY_DELAY_MS - Date.now() + 5);
    const t = setTimeout(() => setNow(Date.now()), wait);
    return () => clearTimeout(t);
  }, [waitingReveal, startedAt]);

  // Tick elapsed time every second while hydrating.
  useEffect(() => {
    if (!hydrating) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [hydrating]);

  if (renderMode || exporting) return null;

  if (error && datasetsCount === 0) {
    return (
      <div
        data-testid="startup-overlay"
        data-startup-state="error"
        className="absolute inset-0 z-30 flex items-center justify-center bg-white/85 backdrop-blur-sm dark:bg-gray-900/85"
      >
        <div className="mx-4 w-full max-w-md rounded-xl border border-rose-200 bg-white px-6 py-5 shadow-lg dark:border-rose-700/60 dark:bg-gray-800">
          <div className="text-sm font-semibold text-rose-800 dark:text-rose-200">
            Could not load FiberBrowser
          </div>
          <p className="mt-1.5 text-xs leading-relaxed text-gray-600 dark:text-gray-300" data-testid="startup-error-message">
            {error}
          </p>
          <div className="mt-4 flex items-center gap-2">
            <button
              type="button"
              data-testid="startup-retry-button"
              onClick={() => retryStartup()}
              className="rounded-md bg-blue-600 px-3 py-1.5 text-xs font-medium text-white shadow-sm hover:bg-blue-700"
            >
              Retry
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (!hydrating || datasetsCount > 0 || waitingReveal) return null;

  const activeList = Object.values(activities)
    .filter(a => a.source === 'server')
    .sort((a, b) => a.startedAt - b.startedAt);
  const primary = activeList[0] ?? null;

  const fallbackLabel = datasetLabels.length
    ? `Opening ${datasetLabels[0]}${datasetLabels.length > 1 ? ` (+${datasetLabels.length - 1})` : ''}…`
    : 'Starting FiberBrowser…';

  const stallText = primary
    ? stallStatusText(primary, serverActivities, now)
    : (startedAt != null && now - startedAt >= 10_000
      ? `Still working (server busy: ${serverActivities[0]?.label ?? fallbackLabel})`
      : null);

  const primaryLine = stallText ?? (primary ? activityText(primary) : fallbackLabel);
  const pct = primary?.progress?.total && primary.progress.total > 0
    ? Math.max(2, Math.min(100, Math.round((primary.progress.done / primary.progress.total) * 100)))
    : null;
  const elapsedMs = startedAt != null ? now - startedAt : 0;

  return (
    <div
      data-testid="startup-overlay"
      data-startup-state="loading"
      role="status"
      aria-live="polite"
      className="absolute inset-0 z-30 flex items-center justify-center bg-white/85 backdrop-blur-sm dark:bg-gray-900/85"
    >
      <div className="mx-4 w-full max-w-md rounded-xl border border-gray-200 bg-white px-6 py-5 shadow-lg dark:border-white/10 dark:bg-gray-800">
        <div className="flex items-center justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2">
            <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-blue-500 motion-reduce:animate-none" aria-hidden="true" />
            <span className="truncate text-sm font-medium text-gray-800 dark:text-gray-100" data-testid="startup-overlay-label">
              {primaryLine}
            </span>
          </div>
          <span className="shrink-0 text-xs tabular-nums text-gray-500 dark:text-gray-400" data-testid="startup-overlay-elapsed">
            {formatElapsed(elapsedMs)}
          </span>
        </div>

        <div className="relative mt-3 h-1.5 w-full overflow-hidden rounded-full bg-blue-500/15">
          {pct != null ? (
            <div
              className="h-full rounded-full bg-blue-500 transition-[width] duration-200"
              style={{ width: `${pct}%` }}
              data-testid="startup-overlay-progress"
            />
          ) : (
            <div className="fb-busy-bar !h-full" aria-hidden="true" />
          )}
        </div>

        {activeList.length > 1 && (
          <ul className="mt-3 space-y-1 border-t border-gray-100 pt-2.5 text-[11px] text-gray-600 dark:border-white/10 dark:text-gray-300">
            {activeList.slice(1, 5).map(a => (
              <li key={a.id} className="flex items-center justify-between gap-2">
                <span className="truncate">{activityText(a)}</span>
                <span className="shrink-0 tabular-nums text-gray-400">{formatElapsed(now - a.startedAt)}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
