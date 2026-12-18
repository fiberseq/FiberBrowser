/**
 * Work in progress, for loading feedback (3.1.5): every backend request (api/trackedFetch.ts), every long task a
 * component wraps (trackActivity) and every running state other stores hold (hooks/useActivityMirrors.ts) is an
 * activity here while it runs. The toolbar's activity chip lists them; a panel shows the ones scoped to it as a thin
 * bar and a short label, and dims its stale content. Nothing is shown for work under ACTIVITY_DELAY_MS (no flicker).
 *
 * Its own store, not the browser store: busy toggles must never reach autosave, history or the live figure state.
 */
import { create } from 'zustand';

/** Work shorter than this shows nothing. */
export const ACTIVITY_DELAY_MS = 250;

export interface ActivityProgress {
  done: number;
  total?: number;
  /** What is counted ("reads"). */
  unit?: string;
}

export interface Activity {
  id: string;
  label: string;
  /** Panel state keys this work is for (none: the toolbar chip only). */
  scope?: string[];
  startedAt: number;
  progress?: ActivityProgress;
  /** The request path, for a request activity. */
  path?: string;
  /** The datasets a request names (dataset_id / dataset_ids), for claims. */
  datasetIds?: string[];
  /** Who asked for a request (ActivityHint.tag), for claims. */
  tag?: string;
  /** A request started inside a labelled task: listed under the task, not on its own. */
  parent?: string;
  /** Requests this task stands for (a running state mirrored from a store): `path`, `path#datasetId` for that
   * dataset's only, or `@tag#datasetId` for one requester's requests for it. Not listed on their own while it runs. */
  claims?: string[];
  /** Shown only while one of these requests (same form as claims) is running: a mirrored flag another component may
   * leave set after its request was dropped (a hidden panel's aborted load) never keeps feedback on. */
  requires?: string[];
  /** Which of a panel's activities its label names first (higher first; then the oldest): a refill or a clustering
   * run over the read reload it causes. */
  rank?: number;
}

interface ActivityState {
  activities: Record<string, Activity>;
  /** Since when some work has run without a break (null: idle). An operation of many short requests in a row is
   * one slow step for the toolbar. */
  busySince: number | null;
}

export const useActivityStore = create<ActivityState>(() => ({ activities: {}, busySince: null }));

/** A break shorter than this between one request and the next does not end a run of work. */
export const BUSY_GAP_MS = 100;
let busySince: number | null = null;
let idleAt: number | null = null;

let nextId = 0;
let ambient: string | null = null;
const now = () => Date.now();

/**
 * The running activities. Changes are published to the store at most every PUBLISH_MS: a view that starts or finishes
 * hundreds of requests (a Plots metaprofile over 200 features x 4 datasets) costs a few store updates and passes of
 * each feedback view, not one per request. (Nothing shows before 250 ms anyway.)
 */
export const PUBLISH_MS = 100;
let live: Record<string, Activity> = {};
let scheduled = false;

/** The map to change: a copy of the published one, made once per microtask (copy on write). */
function draft(): Record<string, Activity> {
  if (live === useActivityStore.getState().activities) live = { ...live };
  if (busySince == null || (idleAt != null && Date.now() - idleAt > BUSY_GAP_MS)) busySince = Date.now();
  idleAt = null;
  if (!scheduled) { scheduled = true; setTimeout(flushActivities, PUBLISH_MS); }
  return live;
}

/** Publish pending changes now (tests; otherwise a timer does). */
export function flushActivities(): void {
  scheduled = false;
  if (!Object.keys(live).length && idleAt == null) idleAt = Date.now();
  const s = useActivityStore.getState();
  if (s.activities === live && s.busySince === busySince) return;
  useActivityStore.setState({ activities: live, busySince });
}

/** The running activities as they are now (including changes not yet published). */
export function currentActivities(): Record<string, Activity> {
  return live;
}

function put(id: string, a: Activity): void {
  draft()[id] = a;
}

export interface ActivityHandle {
  id: string;
  update: (patch: { label?: string; progress?: ActivityProgress }) => void;
  end: () => void;
}

/** Start an activity; `end()` removes it (idempotent). */
export function beginActivity(a: Omit<Activity, 'id' | 'startedAt'> & { id?: string; startedAt?: number }): ActivityHandle {
  const id = a.id ?? `a${++nextId}`;
  put(id, { ...a, id, startedAt: a.startedAt ?? now() });
  let ended = false;
  return {
    id,
    update: patch => {
      if (ended) return;
      const cur = live[id];
      if (cur) put(id, { ...cur, ...patch });
    },
    end: () => {
      if (ended) return;
      ended = true;
      endActivity(id);
    },
  };
}

export function endActivity(id: string): void {
  if (!(id in live)) return;
  delete draft()[id];
  if (!Object.keys(live).length) idleAt = Date.now();
}

/** Set (or with null, clear) the activity with this id: for running states held elsewhere (mirrors). Keeps its start
 * time while it stays set, so re-syncing the same state never restarts the 250 ms delay. */
export function syncActivity(id: string, a: Omit<Activity, 'id' | 'startedAt'> | null): void {
  const cur = live[id];
  if (!a) { if (cur) endActivity(id); return; }
  if (cur && sameActivity(cur, a)) return;
  put(id, { ...a, id, startedAt: cur?.startedAt ?? now() });
}

function sameActivity(cur: Activity, a: Omit<Activity, 'id' | 'startedAt'>): boolean {
  return cur.label === a.label && JSON.stringify(cur.scope ?? null) === JSON.stringify(a.scope ?? null)
    && JSON.stringify(cur.progress ?? null) === JSON.stringify(a.progress ?? null)
    && JSON.stringify(cur.claims ?? null) === JSON.stringify(a.claims ?? null) && cur.rank === a.rank
    && JSON.stringify(cur.requires ?? null) === JSON.stringify(a.requires ?? null);
}

/** The labelled task whose synchronous start is running now (requests it starts are listed under it). */
export function ambientActivity(): string | null {
  return ambient;
}

/**
 * Track a long task under a label: an activity from the call until the promise settles. Requests the work starts
 * synchronously (the API helpers start their fetch before their first await) are listed under this task, not on their
 * own.
 */
export function trackActivity<T>(label: string, work: () => Promise<T>,
  opts: { scope?: string[]; progress?: ActivityProgress } = {}): Promise<T> {
  const handle = beginActivity({ label, ...(opts.scope?.length ? { scope: opts.scope } : {}), ...(opts.progress ? { progress: opts.progress } : {}) });
  const outer = ambient;
  let promise: Promise<T>;
  ambient = handle.id;
  try { promise = work(); }
  catch (error) { handle.end(); throw error; }
  finally { ambient = outer; }
  return promise.finally(handle.end);
}

// ---------------------------------------------------------------------------------------------------------------
// Selectors (pure: the 250 ms delay is a function of the clock passed in).

/** A request's claim keys: its path, and its path for its dataset. */
function requestKeys(a: Activity): string[] {
  if (!a.path) return [];
  const ds = a.datasetIds ?? [];
  return [a.path, ...ds.map(d => `${a.path}#${d}`), ...(a.tag ? ds.map(d => `@${a.tag}#${d}`) : [])];
}

/** Activities to list, whatever their age: not requests listed under a running task or claimed by a running state,
 * not states whose required request is no longer running. Oldest first. */
export function candidateActivities(activities: Record<string, Activity>): Activity[] {
  const all = Object.values(activities);
  const claimed = new Set(all.flatMap(a => a.claims ?? []));
  const running = new Set(all.flatMap(requestKeys));
  return all
    .filter(a => !a.parent || !(a.parent in activities))
    .filter(a => !requestKeys(a).some(k => claimed.has(k)))
    .filter(a => !a.requires || a.requires.some(k => running.has(k)))
    .sort((a, b) => a.startedAt - b.startedAt || a.id.localeCompare(b.id));
}

/** Activities old enough to show at `at` (nothing under ACTIVITY_DELAY_MS). Oldest first. */
export function visibleActivities(activities: Record<string, Activity>, at: number,
  delay = ACTIVITY_DELAY_MS): Activity[] {
  return revealed(candidateActivities(activities), at, delay);
}

export function revealed(list: Activity[], at: number, delay = ACTIVITY_DELAY_MS): Activity[] {
  return list.filter(a => at - a.startedAt >= delay);
}

/** The activity a panel shows (the oldest visible one scoped to it), or null. */
export function panelActivity(activities: Record<string, Activity>, key: string, at: number,
  delay = ACTIVITY_DELAY_MS): Activity | null {
  return pickPanelActivity(visibleActivities(activities, at, delay), key);
}

/** The panel's activity among these: its highest-ranked, then the oldest. */
export function pickPanelActivity(list: Activity[], key: string): Activity | null {
  const mine = list.filter(a => a.scope?.includes(key));
  return mine.sort((a, b) => (b.rank ?? 0) - (a.rank ?? 0) || a.startedAt - b.startedAt)[0] ?? null;
}

/** When the next not-yet-visible activity crosses the delay (ms from `at`), or null when none is waiting. */
export function nextReveal(activities: Record<string, Activity> | Activity[], at: number, delay = ACTIVITY_DELAY_MS): number | null {
  let soonest: number | null = null;
  for (const a of Object.values(activities)) {
    const wait = a.startedAt + delay - at;
    if (wait > 0 && (soonest == null || wait < soonest)) soonest = wait;
  }
  return soonest;
}

/** "Filling from all reads… 1,200 / 24,112 reads". */
export function activityText(a: Pick<Activity, 'label' | 'progress'>): string {
  const p = a.progress;
  if (!p) return a.label;
  const fmt = (n: number) => n.toLocaleString();
  return `${a.label} ${fmt(p.done)}${p.total != null ? ` / ${fmt(p.total)}` : ''}${p.unit ? ` ${p.unit}` : ''}`;
}

/** Reset (tests). */
export function resetActivities(): void {
  ambient = null;
  live = {};
  busySince = null; idleAt = null;
  flushActivities();
}
