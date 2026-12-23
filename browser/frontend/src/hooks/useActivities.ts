/** Loading feedback hooks (stores/activityStore.ts): what to show now, re-rendering only when the activities a
 * component shows change, or when one of them crosses the 250 ms delay (not on every unrelated request). */
import { useEffect, useMemo, useState } from 'react';
import {
  useActivityStore,
  candidateActivities,
  currentActivities,
  nextReveal,
  pickPanelActivity,
  revealed as revealedAt,
  type Activity,
  ACTIVITY_DELAY_MS,
} from '../stores/activityStore';

/** Old enough to show, and still running as published (an activity that ended since the last publication, or
 * whose id a new run of the same state took since, never shows for the old run's age). */
function revealed(list: Activity[], at: number): Activity[] {
  const live = currentActivities();
  return revealedAt(list, at).filter(a => live[a.id]?.startedAt === a.startedAt);
}

type SnapshotTuple = [
  string,
  string,
  number,
  string[] | null,
  Activity['progress'] | null,
  number,
  string | null,
  string | null,
  Activity['source'] | null,
  string | null,
  number | null,
  string[] | null,
];

/** The fields a view shows (a snapshot that changes only when they do). */
function snapshot(list: Activity[]): string {
  return JSON.stringify(list.map((a): SnapshotTuple => [
    a.id,
    a.label,
    a.startedAt,
    a.scope ?? null,
    a.progress ?? null,
    a.rank ?? 0,
    a.phase ?? null,
    a.waitingOnLock ?? null,
    a.source ?? null,
    a.serverKind ?? null,
    a.lastProgressAt ?? null,
    a.datasetIds ?? null,
  ]));
}

function parse(json: string): Activity[] {
  return (JSON.parse(json) as SnapshotTuple[])
    .map(([id, label, startedAt, scope, progress, rank, phase, waitingOnLock, source, serverKind, lastProgressAt, datasetIds]) => ({
      id,
      label,
      startedAt,
      rank,
      ...(scope ? { scope } : {}),
      ...(progress ? { progress } : {}),
      ...(phase ? { phase } : {}),
      ...(waitingOnLock ? { waitingOnLock } : {}),
      ...(source ? { source } : {}),
      ...(serverKind ? { serverKind } : {}),
      ...(lastProgressAt != null ? { lastProgressAt } : {}),
      ...(datasetIds ? { datasetIds } : {}),
    }));
}

/** The listed activities `filter` keeps (any age), re-rendering only when they change. */
function useCandidates(filter: (a: Activity) => boolean, key: string): Activity[] {
  // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` names the filter
  const select = useMemo(() => (s: { activities: Record<string, Activity> }) => snapshot(candidateActivities(s.activities).filter(filter)), [key]);
  const json = useActivityStore(select);
  return useMemo(() => parse(json), [json]);
}

/** The time to show them at: a timer wakes the component when waiting work crosses the delay. */
function useRevealClock(list: Activity[]): number {
  const [at, setAt] = useState(() => Date.now());
  const current = Math.max(at, Date.now());
  const wait = nextReveal(list, current, ACTIVITY_DELAY_MS);
  useEffect(() => {
    if (wait == null) return;
    const timer = setTimeout(() => setAt(Date.now()), wait + 5);
    return () => clearTimeout(timer);
  }, [list, wait]);
  return current;
}

/** Every activity to list now (oldest first). The toolbar counts a run of work without a break as one step: once
 * it has lasted 250 ms, whatever runs is listed, even when each request of the run was short (80 Plots requests in
 * a row, an export in eight parts). */
export function useVisibleActivities(): Activity[] {
  const list = useCandidates(() => true, '*');
  const busySince = useActivityStore(s => s.busySince);
  const run = useMemo(() => (busySince == null ? list
    : list.map(a => (a.startedAt > busySince ? { ...a, runStart: busySince } : a))), [list, busySince]);
  const at = useRevealClock(run.map(a => ('runStart' in a ? { ...a, startedAt: (a as { runStart: number }).runStart } : a)));
  const live = currentActivities();
  return run.filter(a => live[a.id]?.startedAt === a.startedAt
    && at - ('runStart' in a ? (a as { runStart: number }).runStart : a.startedAt) >= ACTIVITY_DELAY_MS)
    .map(a => { if (!('runStart' in a)) return a; const { runStart: _r, ...rest } = a as Activity & { runStart: number }; return rest; });
}

/** The visible activities whose id starts with `prefix` (e.g. 'm:refill:'), or matching a serverKind. */
export function useVisibleActivitiesWithId(prefix: string, serverKind?: string): Activity[] {
  const list = useCandidates(
    a => a.id.startsWith(prefix) || (!!serverKind && a.serverKind === serverKind),
    `id:${prefix}:${serverKind ?? ''}`,
  );
  return revealed(list, useRevealClock(list));
}

/** The activity a panel shows now, or null. */
export function usePanelActivity(key: string | null | undefined): Activity | null {
  const list = useCandidates(a => !!key && !!a.scope?.includes(key), `panel:${key ?? ''}`);
  const shown = revealed(list, useRevealClock(list));
  return key ? pickPanelActivity(shown, key) : null;
}
