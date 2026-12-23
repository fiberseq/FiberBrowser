/**
 * Work in progress, for loading feedback (3.1.5 + server progress visibility):
 * every backend request (api/trackedFetch.ts), every long task a component wraps
 * (trackActivity), every running state other stores hold (hooks/useActivityMirrors.ts),
 * and every active server-side operation polled from GET /api/activity or heartbeats
 * (hooks/useServerActivity.ts) is merged here. The toolbar's activity chip lists them;
 * a panel shows the ones scoped to it as a progress bar and short label (with phase,
 * counts, or lock-wait status), and dims its stale content. Nothing is shown for work
 * under ACTIVITY_DELAY_MS (no flicker).
 *
 * Its own store, not the browser store: busy toggles must never reach autosave,
 * history or the live figure state.
 */
import { create } from 'zustand';
import type { ServerActivityItem } from '../api/activity';

/** Work shorter than this shows nothing. */
export const ACTIVITY_DELAY_MS = 250;

/** Pending work with no server progress for at least this long shows a stall reassurance message. */
export const ACTIVITY_STALL_MS = 10_000;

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
  /** Server-reported sub-phase ("reading index", "fit 3/8", "decoding reads"). */
  phase?: string;
  /** Lock contention notice from the server ("Waiting for another job…"). */
  waitingOnLock?: string;
  /** Origin: 'server' when reported by GET /api/activity or heartbeat. */
  source?: 'client' | 'server';
  /** Canonical server operation kind (reads_compact, cluster_fit, refill, ...). */
  serverKind?: string;
  /** Last timestamp (ms) when progress, phase, or lock state changed (for >10 s stall detection). */
  lastProgressAt?: number;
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
  /** Generic client mirror IDs hidden while this richer server activity covers them. */
  supersedes?: string[];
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
  /** Raw server activities from the latest /api/activity or heartbeat response. */
  serverActivities: ServerActivityItem[];
  /** Epoch ms of the latest successful server activity poll (or heartbeat ingest). */
  lastServerPollAt: number | null;
  /** False after a server activity poll fails with a network/server error until the next succeeds. */
  serverReachable: boolean;
}

export const useActivityStore = create<ActivityState>(() => ({
  activities: {},
  busySince: null,
  serverActivities: [],
  lastServerPollAt: null,
  serverReachable: true,
}));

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
let latestServerActivities: ServerActivityItem[] = [];
let latestServerPollAt: number | null = null;
let latestServerReachable = true;
let latestServerRev = -1;
let latestServerId: string | null = null;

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
  if (
    s.activities === live
    && s.busySince === busySince
    && s.serverActivities === latestServerActivities
    && s.lastServerPollAt === latestServerPollAt
    && s.serverReachable === latestServerReachable
  ) return;
  useActivityStore.setState({
    activities: live,
    busySince,
    serverActivities: latestServerActivities,
    lastServerPollAt: latestServerPollAt,
    serverReachable: latestServerReachable,
  });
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
  update: (patch: { label?: string; progress?: ActivityProgress; phase?: string; waitingOnLock?: string }) => void;
  end: () => void;
}

/** Start an activity; `end()` removes it (idempotent). */
export function beginActivity(a: Omit<Activity, 'id' | 'startedAt'> & { id?: string; startedAt?: number }): ActivityHandle {
  const id = a.id ?? `a${++nextId}`;
  const startedAt = a.startedAt ?? now();
  put(id, { ...a, id, startedAt, lastProgressAt: a.lastProgressAt ?? startedAt });
  let ended = false;
  return {
    id,
    update: patch => {
      if (ended) return;
      const cur = live[id];
      if (!cur) return;
      const progressed = (patch.progress !== undefined && JSON.stringify(patch.progress) !== JSON.stringify(cur.progress))
        || (patch.phase !== undefined && patch.phase !== cur.phase)
        || (patch.waitingOnLock !== undefined && patch.waitingOnLock !== cur.waitingOnLock);
      put(id, { ...cur, ...patch, ...(progressed ? { lastProgressAt: now() } : {}) });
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
  const at = now();
  const progressed = !cur
    || JSON.stringify(cur.progress ?? null) !== JSON.stringify(a.progress ?? null)
    || cur.phase !== a.phase
    || cur.waitingOnLock !== a.waitingOnLock;
  put(id, {
    ...a,
    id,
    startedAt: cur?.startedAt ?? at,
    lastProgressAt: progressed ? at : (cur?.lastProgressAt ?? cur?.startedAt ?? at),
  });
}

function sameActivity(cur: Activity, a: Omit<Activity, 'id' | 'startedAt'>): boolean {
  return cur.label === a.label
    && cur.phase === a.phase
    && cur.waitingOnLock === a.waitingOnLock
    && cur.source === a.source
    && cur.serverKind === a.serverKind
    && JSON.stringify(cur.scope ?? null) === JSON.stringify(a.scope ?? null)
    && JSON.stringify(cur.datasetIds ?? null) === JSON.stringify(a.datasetIds ?? null)
    && JSON.stringify(cur.progress ?? null) === JSON.stringify(a.progress ?? null)
    && JSON.stringify(cur.claims ?? null) === JSON.stringify(a.claims ?? null)
    && JSON.stringify(cur.supersedes ?? null) === JSON.stringify(a.supersedes ?? null)
    && cur.rank === a.rank
    && JSON.stringify(cur.requires ?? null) === JSON.stringify(a.requires ?? null);
}

/** Map a server activity's kind & affected datasets/panels to claim keys, superseded mirror IDs, and rank. */
function serverActivityMeta(item: ServerActivityItem, scope: string[]): {
  claims: string[];
  supersedes: string[];
  rank: number;
} {
  const ds = item.datasets?.length ? item.datasets : (item.dataset ? [item.dataset] : []);
  switch (item.kind) {
    case 'reads_compact':
    case 'working_set':
    case 'sv_summary':
      return {
        rank: 2,
        claims: ds.length
          ? ds.flatMap(d => [
            `@readtrack#${d}`,
            `/api/reads/compact#${d}`,
            `/api/reads/compact_all#${d}`,
            `/api/linked/reads/compact#${d}`,
          ])
          : ['/api/reads/compact', '/api/reads/compact_all'],
        supersedes: scope.map(k => `m:reads:${k}`),
      };
    case 'refill':
      return {
        rank: 4,
        claims: ['/api/assign_to_clusters', ...ds.map(d => `/api/assign_to_clusters#${d}`)],
        supersedes: scope.map(k => `m:refill:${k}`),
      };
    case 'cluster_fit':
      return {
        rank: 4,
        claims: [
          '/api/cluster_all', '/api/cluster', '/api/cluster_matched_views',
          '/api/cluster_expand', '/api/cluster_projection',
          '/api/dissolve_cluster', '/api/auto_cull_clusters',
        ],
        supersedes: ['f:clustering'],
      };
    case 'scan_peaks':
      return { rank: 2, claims: ['/api/scan_peaks'], supersedes: ['j:scan'] };
    case 'sort_reads':
      return { rank: 2, claims: ['/api/sort_reads'], supersedes: [] };
    case 'popout_materialize':
      return { rank: 3, claims: ['/api/datasets/pop_out_clusters'], supersedes: [] };
    case 'genome_load':
    case 'gtf_load':
      return { rank: 2, claims: ['/api/load_genome', '/api/load_fasta', '/api/load_gtf'], supersedes: [] };
    case 'initial_position':
      return { rank: 0, claims: ['/api/status'], supersedes: [] };
    case 'bam_open':
      return { rank: 2, claims: ['/api/datasets/add', '/api/datasets/add_url'], supersedes: [] };
    case 'export':
      return {
        rank: 2,
        claims: [
          '/api/reads/export_bam', '/api/lift/export_bam', '/api/tracks/export',
          '/api/session/export', '/api/render', '/api/render/figure',
          '/api/footprint/derived_layers/export',
        ],
        supersedes: [],
      };
    case 'hub_scan':
      return { rank: 2, claims: ['/api/scan/jobs'], supersedes: ['x:hub'] };
    case 'hub_assoc':
      return { rank: 2, claims: ['/api/hub/assoc/jobs'], supersedes: ['x:assoc'] };
    case 'nuc_job':
      return { rank: 2, claims: ['/api/nuc/jobs'], supersedes: ['x:nuc'] };
    case 'consensus_job':
      return { rank: 2, claims: ['/api/footprint/consensus/jobs'], supersedes: ['j:consensus'] };
    case 'pipeline_job':
      return { rank: 2, claims: ['/api/pipeline/jobs'], supersedes: [] };
    default:
      return { rank: 1, claims: [], supersedes: [] };
  }
}

/**
 * Merge the latest server activity list from GET /api/activity (or heartbeat) into the tracker.
 * Preserves each server job's start time and tracks when progress/phase last changed so stalled
 * requests (>10 s with no progress) can show a clear status notice.
 */
export function syncServerActivities(
  items: ServerActivityItem[],
  resolvePanels: (item: ServerActivityItem) => string[] = () => [],
  at: number = now(),
  rev?: number,
  serverId?: string,
): void {
  // Detect a restarted server via its per-process server_id and reset revision ordering cleanly.
  if (serverId) {
    if (latestServerId !== null && latestServerId !== serverId) {
      latestServerRev = -1;
    }
    latestServerId = serverId;
  }
  // Discard out-of-order snapshots (e.g. a slower /api/tabs/heartbeat arriving after a newer /api/activity poll).
  // Allow a fresh revision sequence after a disconnect/server restart even when serverId is absent.
  if (typeof rev === 'number' && Number.isFinite(rev)) {
    if (latestServerRev >= 0 && rev < latestServerRev && !(rev <= 1 && !latestServerReachable)) {
      return;
    }
    latestServerRev = rev;
  }
  const visible = items.filter(item => !item.background);
  latestServerActivities = visible;
  latestServerPollAt = at;
  latestServerReachable = true;

  const seen = new Set<string>();
  let mutated = false;

  for (const item of visible) {
    const id = `srv:${item.id}`;
    seen.add(id);
    const scope = resolvePanels(item);
    const ds = item.datasets?.length ? item.datasets : (item.dataset ? [item.dataset] : []);
    const progress: ActivityProgress | undefined = typeof item.done === 'number'
      ? {
        done: item.done,
        ...(typeof item.total === 'number' ? { total: item.total } : {}),
        ...(item.unit ? { unit: item.unit } : {}),
      }
      : undefined;
    const meta = serverActivityMeta(item, scope);
    const next: Omit<Activity, 'id' | 'startedAt'> = {
      label: item.label,
      source: 'server',
      serverKind: item.kind,
      rank: item.waiting_on_lock ? Math.max(meta.rank, 3) : meta.rank,
      ...(scope.length ? { scope } : {}),
      ...(ds.length ? { datasetIds: ds } : {}),
      ...(item.phase ? { phase: item.phase } : {}),
      ...(item.waiting_on_lock ? { waitingOnLock: item.waiting_on_lock } : {}),
      ...(progress ? { progress } : {}),
      ...(meta.claims.length ? { claims: meta.claims } : {}),
      ...(meta.supersedes.length ? { supersedes: meta.supersedes } : {}),
    };
    const cur = live[id];
    if (cur && sameActivity(cur, next)) continue;
    const progressed = !cur
      || JSON.stringify(cur.progress ?? null) !== JSON.stringify(next.progress ?? null)
      || cur.phase !== next.phase
      || cur.waitingOnLock !== next.waitingOnLock;
    const anchoredStart = cur?.startedAt ?? Math.min(at, at - Math.max(0, item.elapsed_ms ?? 0));
    put(id, {
      ...next,
      id,
      startedAt: anchoredStart,
      lastProgressAt: progressed ? at : (cur?.lastProgressAt ?? anchoredStart),
    });
    mutated = true;
  }

  for (const existingId of Object.keys(live)) {
    if (existingId.startsWith('srv:') && !seen.has(existingId)) {
      endActivity(existingId);
      mutated = true;
    }
  }

  // Publish serverActivities metadata even when active list is unchanged (e.g. reachable recovered).
  if (!mutated) {
    const s = useActivityStore.getState();
    if (s.serverActivities.length !== visible.length || !s.serverReachable) {
      useActivityStore.setState({
        serverActivities: visible,
        lastServerPollAt: at,
        serverReachable: true,
      });
    }
  } else {
    flushActivities();
  }
}

/** Remap panel scopes on already-merged server activities when panel layout changes,
 * without touching server connectivity state or revision ordering. */
export function remapServerActivityPanels(
  resolvePanels: (item: ServerActivityItem) => string[],
): void {
  if (!latestServerActivities.length) return;
  let mutated = false;
  for (const item of latestServerActivities) {
    const id = `srv:${item.id}`;
    const cur = live[id];
    if (!cur) continue;
    const scope = resolvePanels(item);
    const meta = serverActivityMeta(item, scope);
    const next: Omit<Activity, 'id' | 'startedAt'> = {
      ...cur,
      ...(scope.length ? { scope } : { scope: undefined }),
      ...(meta.claims.length ? { claims: meta.claims } : { claims: undefined }),
      ...(meta.supersedes.length ? { supersedes: meta.supersedes } : { supersedes: undefined }),
    };
    if (!next.scope) delete next.scope;
    if (!next.claims) delete next.claims;
    if (!next.supersedes) delete next.supersedes;
    if (sameActivity(cur, next)) continue;
    put(id, { ...next, id, startedAt: cur.startedAt, lastProgressAt: cur.lastProgressAt });
    mutated = true;
  }
  if (mutated) flushActivities();
}

/** Record whether /api/activity polling succeeded (preserves client-tracked requests; clears
 * stale server entries once connectivity is confirmed lost so panels do not stay dimmed forever). */
export function markServerActivityUnreachable(clearStale = false): void {
  latestServerReachable = false;
  let mutated = false;
  if (clearStale) {
    latestServerActivities = [];
    for (const existingId of Object.keys(live)) {
      if (existingId.startsWith('srv:')) {
        endActivity(existingId);
        mutated = true;
      }
    }
  }
  if (mutated) {
    flushActivities();
  } else {
    const s = useActivityStore.getState();
    if (s.serverReachable || (clearStale && s.serverActivities.length > 0)) {
      useActivityStore.setState({
        serverReachable: false,
        ...(clearStale ? { serverActivities: [] } : {}),
      });
    }
  }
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
 * not generic client mirrors superseded by a live server activity, not states whose required request is no longer
 * running. Oldest first. */
export function candidateActivities(activities: Record<string, Activity>): Activity[] {
  const all = Object.values(activities);
  const claimed = new Set(all.flatMap(a => a.claims ?? []));
  const superseded = new Set(all.flatMap(a => a.supersedes ?? []));
  const running = new Set(all.flatMap(requestKeys));
  return all
    .filter(a => !superseded.has(a.id))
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

/** Format an activity for panels and toolbar:
 * - Waiting on lock: "Waiting for another job…"
 * - Phase with embedded fraction: "Clustering 2 panels… fit 3/8"
 * - Progress: "Loading reads… 12,400 / 36,915" or "Filling from all reads… 1,200 / 24,112 reads"
 * - Phase only: "Opening Sample A… reading index"
 */
export function activityText(a: Pick<Activity, 'label' | 'progress' | 'phase' | 'waitingOnLock' | 'serverKind'>): string {
  if (a.waitingOnLock) return a.waitingOnLock;
  const p = a.progress;
  const phase = a.phase?.trim() || '';
  const fmt = (n: number) => n.toLocaleString();
  if (phase && /\d+\s*\/\s*\d+/.test(phase)) {
    return `${a.label} ${phase}`;
  }
  if (p) {
    const counts = `${fmt(p.done)}${p.total != null ? ` / ${fmt(p.total)}` : ''}`;
    const showUnit = p.unit && !(a.serverKind === 'reads_compact' && p.total != null);
    const prog = `${counts}${showUnit ? ` ${p.unit}` : ''}`;
    if (phase && !['decoding reads', 'reading BAM', 'assigning reads', 'building working set'].includes(phase)) {
      return `${a.label} ${phase} · ${prog}`;
    }
    return `${a.label} ${prog}`;
  }
  if (phase) return `${a.label} ${phase}`;
  return a.label;
}

/** When an activity has waited >= ACTIVITY_STALL_MS without progress updates, return a clear reassurance message
 * naming what the server is busy with; otherwise null. */
export function stallStatusText(
  a: Pick<Activity, 'label' | 'startedAt' | 'lastProgressAt' | 'waitingOnLock' | 'datasetIds' | 'scope'>,
  serverActivities: ServerActivityItem[],
  at: number,
  threshold = ACTIVITY_STALL_MS,
): string | null {
  if (a.waitingOnLock) return null;
  const ref = a.lastProgressAt ?? a.startedAt;
  if (at - ref < threshold) return null;
  const dsSet = new Set(a.datasetIds ?? []);
  const match = serverActivities.find(s => !s.background && (
    (s.dataset && dsSet.has(s.dataset)) || s.datasets?.some(d => dsSet.has(d))
  )) ?? serverActivities.find(s => !s.background);
  const busyLabel = match
    ? (match.waiting_on_lock || (match.phase ? `${match.label} ${match.phase}` : match.label))
    : a.label;
  return `Still working (server busy: ${busyLabel})`;
}

/** Combined display label: stall reassurance after 10 s without progress, else live activityText. */
export function activityDisplayText(
  a: Pick<Activity, 'label' | 'progress' | 'phase' | 'waitingOnLock' | 'serverKind' | 'startedAt' | 'lastProgressAt' | 'datasetIds' | 'scope'>,
  serverActivities: ServerActivityItem[],
  at: number,
): string {
  return stallStatusText(a, serverActivities, at) ?? activityText(a);
}

/** Reset (tests). */
export function resetActivities(): void {
  ambient = null;
  live = {};
  busySince = null;
  idleAt = null;
  latestServerActivities = [];
  latestServerPollAt = null;
  latestServerReachable = true;
  latestServerRev = -1;
  latestServerId = null;
  flushActivities();
}
