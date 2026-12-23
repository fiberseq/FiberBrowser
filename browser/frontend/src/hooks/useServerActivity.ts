/**
 * Polls GET /api/activity (~1 s while anything is pending, backing off when idle)
 * and merges server-side operations into activityStore so panels, toolbar, and
 * startup overlay always show live server work — including work started outside
 * this page (startup, other windows, Python client).
 */
import { useEffect } from 'react';
import { getServerActivity, type ServerActivityItem } from '../api/activity';
import {
  currentActivities,
  markServerActivityUnreachable,
  remapServerActivityPanels,
  syncServerActivities,
  useActivityStore,
} from '../stores/activityStore';
import { useBrowserStore } from '../stores/browserStore';
import { useStartupStore } from '../stores/startupStore';

export const POLL_ACTIVE_MS = 1_000;
export const POLL_IDLE_BACKOFF_MS = [2_000, 4_000, 8_000, 15_000] as const;

/** Pure backoff schedule: 1 s while any client/server/startup work is pending; exponential backoff when idle. */
export function nextActivityPollDelayMs(opts: { hasPending: boolean; consecutiveIdle: number }): number {
  if (opts.hasPending) return POLL_ACTIVE_MS;
  const idx = Math.min(Math.max(0, opts.consecutiveIdle - 1), POLL_IDLE_BACKOFF_MS.length - 1);
  return POLL_IDLE_BACKOFF_MS[idx];
}

/** Map a server activity's datasets/panel fields onto currently mounted dataset panel stateKeys. */
export function resolveServerActivityPanels(
  item: ServerActivityItem,
  panels: Array<{ contentType?: string; datasetId?: string | null; stateKey?: string | null }>,
): string[] {
  // Startup initial-position probing belongs in StartupOverlay and the toolbar job list,
  // never overriding an already-mounted panel's own read-load or clustering progress.
  if (item.kind === 'initial_position') return [];
  const explicitPanels = new Set<string>(item.panels ?? []);
  if (item.panel) explicitPanels.add(item.panel);
  const dsSet = new Set<string>(item.datasets ?? []);
  if (item.dataset) dsSet.add(item.dataset);
  const out: string[] = [];
  for (const p of panels) {
    if (p.contentType !== 'dataset' || !p.datasetId) continue;
    const key = p.stateKey ?? p.datasetId;
    // Explicit panel identity is exclusive so sibling split/copied panels (e.g. MAT vs PAT)
    // sharing a dataset do not receive each other's progress.
    if (explicitPanels.size > 0) {
      if (explicitPanels.has(key) && !out.includes(key)) out.push(key);
    } else if (dsSet.has(p.datasetId)) {
      if (!out.includes(key)) out.push(key);
    }
  }
  return out;
}

const wakeListeners = new Set<() => void>();

/** Feed activity snapshots piggybacked on /api/tabs/heartbeat into the tracker and wake fast polling if busy. */
export function ingestHeartbeatActivity(
  items: ServerActivityItem[] | null | undefined,
  rev?: number,
  serverId?: string,
): void {
  if (!Array.isArray(items)) return;
  const panels = useBrowserStore.getState().panels;
  syncServerActivities(items, item => resolveServerActivityPanels(item, panels), undefined, rev, serverId);
  if (items.some(a => !a.background)) {
    for (const wake of wakeListeners) wake();
  }
}

export function useServerActivity(): void {
  useEffect(() => {
    if (typeof window !== 'undefined' && (window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE) {
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let inflight: AbortController | null = null;
    let consecutiveIdle = 0;
    let consecutiveFailures = 0;
    let lastPollAt = 0;

    const hasPendingWork = (serverCount: number): boolean => {
      if (serverCount > 0) return true;
      if (useStartupStore.getState().hydrating) return true;
      const acts = currentActivities();
      return Object.keys(acts).length > 0;
    };

    const schedule = (delayMs: number) => {
      if (cancelled) return;
      if (timer != null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        void pollOnce();
      }, delayMs);
    };

    const pollOnce = async () => {
      if (cancelled) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        // Pause background-tab polling; visibilitychange wakes it immediately.
        schedule(POLL_IDLE_BACKOFF_MS[POLL_IDLE_BACKOFF_MS.length - 1]);
        return;
      }
      if (inflight) return;
      const controller = new AbortController();
      inflight = controller;
      lastPollAt = Date.now();
      let timedOut = false;
      const pollTimeout = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, 8_000);
      let serverCount = 0;
      try {
        const res = await getServerActivity(controller.signal);
        if (cancelled) return;
        consecutiveFailures = 0;
        const panels = useBrowserStore.getState().panels;
        syncServerActivities(res.activities, item => resolveServerActivityPanels(item, panels), undefined, res.rev, res.server_id);
        serverCount = res.activities.filter(a => !a.background).length;
      } catch (err) {
        if (cancelled) return;
        if (!timedOut && err instanceof DOMException && err.name === 'AbortError') return;
        consecutiveFailures += 1;
        // Clear stale server entries after 2 consecutive failures so disconnected panels do not stay dimmed forever.
        markServerActivityUnreachable(consecutiveFailures >= 2);
      } finally {
        clearTimeout(pollTimeout);
        if (inflight === controller) inflight = null;
      }
      const pending = hasPendingWork(serverCount);
      consecutiveIdle = pending ? 0 : consecutiveIdle + 1;
      schedule(nextActivityPollDelayMs({ hasPending: pending, consecutiveIdle }));
    };

    const wakeNow = () => {
      if (cancelled || inflight) return;
      consecutiveIdle = 0;
      const sinceLast = Date.now() - lastPollAt;
      // Poll promptly when transitioning from idle -> busy without hammering.
      schedule(sinceLast >= 300 ? 50 : Math.max(50, 300 - sinceLast));
    };

    wakeListeners.add(wakeNow);

    // Wake immediately when client activities appear or startup hydration begins.
    let hadClientWork = Object.keys(currentActivities()).length > 0;
    const offActivity = useActivityStore.subscribe(s => {
      const hasWork = Object.keys(s.activities).length > 0;
      if (hasWork && !hadClientWork) wakeNow();
      hadClientWork = hasWork;
    });
    const offStartup = useStartupStore.subscribe((s, prev) => {
      if (s.hydrating && !prev.hydrating) wakeNow();
    });
    // Re-resolve panel scopes when datasets/panels mount while server work is already active
    // without changing serverReachable or revision ordering.
    const offPanels = useBrowserStore.subscribe((s, prev) => {
      if (s.panels === prev.panels) return;
      remapServerActivityPanels(item => resolveServerActivityPanels(item, s.panels));
    });

    const onVisibility = () => {
      if (document.visibilityState === 'visible') wakeNow();
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }

    // Immediate first poll so startup work appears within <1 s.
    void pollOnce();

    return () => {
      cancelled = true;
      wakeListeners.delete(wakeNow);
      if (timer != null) clearTimeout(timer);
      inflight?.abort();
      offActivity();
      offStartup();
      offPanels();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
    };
  }, []);
}
