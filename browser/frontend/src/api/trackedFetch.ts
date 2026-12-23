/**
 * The one place the frontend calls the network (guard: api/trackedFetch.guard.test.ts). Every request is an activity
 * (stores/activityStore.ts) while it runs, so any slow step shows loading feedback after 250 ms without the caller
 * doing anything: a default label from the request path, or the caller's own (`activity` in the request options).
 * Background syncs, status polls and low-priority prefetches are not listed: they run all the time and say nothing
 * the user is waiting for.
 */
import { ambientActivity, beginActivity, type ActivityHandle } from '../stores/activityStore';

export interface ActivityHint {
  /** The label shown (default: from the request path). */
  label?: string;
  /** Panel state keys the request is for: their panels show it. */
  scope?: string[];
  /** Not listed (background work). */
  quiet?: boolean;
  /** A warm-up that changes nothing (api/sharedFetch.ts): not a foreground read, so it neither delays idle-time work
   * (settings adoption, prefetch) nor drops the loaded reads. */
  background?: boolean;
  /** Who asked (a read panel's own load: 'readtrack'): a mirrored state claims its owner's requests only. */
  tag?: string;
}

/** A read panel's own read requests (hooks/useActivityMirrors.ts claims them per dataset). */
export const READ_TRACK_ACTIVITY: ActivityHint = { tag: 'readtrack' };

export type TrackedRequestInit = RequestInit & { activity?: ActivityHint; priority?: string };

/** Requests that run on their own all the time (syncs, heartbeats, status polls): never listed. */
const QUIET_PATHS: RegExp[] = [
  /^\/api\/activity$/,
  /^\/api\/render\/live_state$/, /^\/api\/tabs\/heartbeat$/, /^\/api\/jupyter\//, /^\/api\/regions\/catalog$/,
  /^\/api\/preferences\/analysis$/, /^\/api\/dafc\/status$/, /^\/api\/microc\/expected_status$/,
  /^\/api\/primer_progress$/, /^\/api\/nl\/(share_status|log_session|feedback)$/,
  /^\/api\/version$/, /^\/api\/lift\/enabled$/, /^\/api\/app\//, /^\/api\/sandbox/, /^\/api\/workspace/,
  // Nested subsystem status/progress polls only — never top-level /api/status (awaited at startup & dataset open).
  /^\/api\/.+\/status$/, /\/progress$/,
  /^\/api\/graph\/requests\//, /^\/api\/quality\/impact$/,
  // Background refresh: the Library list's (every 1.5-10 s).
  /^\/api\/library$/,
  // Live-lift navigation data is loaded in the background (mapping reads whatever is loaded).
  /^\/api\/lift\/(summary|outline|tiles)$/,
];

/** Polls that are background only when they read (a GET): a linked session's (every second). The same path also
 * creates and deletes sessions, which are listed. */
const QUIET_GET_PATHS: RegExp[] = [/^\/api\/linked\/session\//,
  // Job polls (each job's state, every ~1 s; a job the server forgot answers 404 forever).
  // Submitting (POST), cancelling, retrying, deleting, or reading QC/logs are listed.
  /^\/api\/nuc\/jobs\/[^/]+$/, /^\/api\/scan\/jobs\/[^/]+$/, /^\/api\/hub\/assoc\/jobs\/[^/]+$/,
  /^\/api\/footprint\/consensus\/jobs\/[^/]+$/,
  /^\/api\/pipeline\/jobs(?:\/[^/]+)?$/];

/** Default labels by request path (first match). */
const LABELS: Array<[RegExp, string]> = [
  // Awaited by opening a dataset and by startup (the view and reference to use): not a background poll.
  [/^\/api\/status$/, 'Checking the server…'],
  [/export/, 'Exporting…'],
  [/^\/api\/quality_filters$/, 'Applying read filters…'],
  // A page joining its workspace's read settings (hooks/readSettingsJoin.ts): its first reads wait for it.
  [/^\/api\/read_settings\/join$/, 'Applying read filters…'],
  // Sidebar New Window: a second server starting (up to tens of seconds).
  [/^\/api\/new-window$/, 'Starting a new window…'],
  [/^\/api\/reads\/stats$/, 'Counting reads…'],
  [/^\/api\/reads\/regions$/, 'Scanning regions…'],
  [/^\/api\/features\/states$/, 'Reading feature states…'],
  [/^\/api\/read_sets$/, 'Preparing reads…'],
  [/^\/api\/(reads\/compact(_all)?|linked\/reads\/compact)$/, 'Loading reads…'],
  [/^\/api\/reads\//, 'Loading reads…'],
  [/^\/api\/coverage/, 'Loading coverage…'],
  [/^\/api\/(tracks|annotations|bigbed|beds|overlays|features)\b/, 'Loading tracks…'],
  [/^\/api\/cluster_all$/, 'Clustering…'],
  [/^\/api\/assign_to_clusters$/, 'Assigning reads to clusters…'],
  [/^\/api\/(cluster|dissolve_cluster|auto_cull_clusters|cluster_projection|sort_reads)/, 'Updating clusters…'],
  [/^\/api\/scan_peaks$/, 'Scanning peaks…'],
  [/^\/api\/scan\//, 'Scanning…'],
  [/^\/api\/nuc\//, 'Nucleosome analysis…'],
  [/^\/api\/hub\//, 'Finding features…'],
  [/^\/api\/plots\//, 'Computing plot…'],
  [/^\/api\/variants\//, 'Computing variants…'],
  [/^\/api\/(footprint|coacc|differences|insertions|alt_allele)/, 'Analysing…'],
  [/^\/api\/graph\//, 'Loading graph…'],
  [/^\/api\/lift\//, 'Lifting…'],
  [/^\/api\/session/, 'Opening session…'],
  [/^\/api\/datasets\/pop_out_clusters$/, 'Creating cluster dataset…'],
  [/^\/api\/datasets\/[^/]+\/read_pool\/refresh$/, 'Updating cluster dataset…'],
  [/^\/api\/datasets\/[^/]+\/read_pool\/freeze$/, 'Freezing cluster dataset…'],
  [/^\/api\/datasets\/read_pool\/restore$/, 'Restoring cluster dataset…'],
  [/^\/api\/popout_tree\/open$/, 'Opening pop-out dataset…'],
  [/^\/api\/popout_tree\/trim$/, 'Trimming pop-out tree…'],
  [/^\/api\/popout_tree\/(undo|redo)$/, 'Updating pop-out tree…'],
  [/^\/api\/popout_tree\/(export|import)$/, 'Loading pop-out tree…'],
  [/^\/api\/popout_tree/, 'Syncing pop-out tree…'],
  [/^\/api\/(datasets|files|library|demo|remote|read_sets)/, 'Opening data…'],
  [/^\/api\/(genome|reference|panel_genomes)/, 'Loading reference…'],
  [/^\/api\/(export|image)/, 'Exporting…'],
  [/^\/api\/sequence_search/, 'Searching sequence…'],
  [/^\/api\/pipeline\/jobs\/[^/]+\/cancel$/, 'Cancelling FiberHMM run…'],
  [/^\/api\/pipeline\/jobs\/[^/]+\/retry$/, 'Retrying FiberHMM run…'],
  [/^\/api\/pipeline\/jobs\/[^/]+\/qc$/, 'Loading run QC…'],
  [/^\/api\/pipeline\//, 'Starting FiberHMM run…'],
];

export function requestPath(url: string): string {
  try { return new URL(url, 'http://localhost').pathname; } catch { return url; }
}

/** The datasets a request names in its query (dataset_id, or dataset_ids), for claims. */
export function requestDatasets(url: string): string[] {
  try {
    const q = new URL(url, 'http://localhost').searchParams;
    return (q.get('dataset_ids') ?? q.get('dataset_id') ?? '').split(',').filter(Boolean);
  } catch { return []; }
}

export function defaultActivityLabel(path: string): string {
  return LABELS.find(([re]) => re.test(path))?.[1] ?? 'Working…';
}

export function isQuietRequest(path: string, init?: TrackedRequestInit): boolean {
  if (init?.activity?.quiet) return true;
  if (init?.priority === 'low' || init?.keepalive) return true;
  if (!path.startsWith('/api/')) return true;
  const method = (init?.method ?? 'GET').toUpperCase();
  if (method === 'GET' && QUIET_GET_PATHS.some(re => re.test(path))) return true;
  return QUIET_PATHS.some(re => re.test(path));
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
}

/** Begin the activity for a request (null: not listed). Callers that read a body after the headers end it then. */
export function beginRequestActivity(input: RequestInfo | URL, init?: TrackedRequestInit): ActivityHandle | null {
  const url = urlOf(input);
  const path = requestPath(url);
  if (isQuietRequest(path, init)) return null;
  const parent = ambientActivity();
  const hint = init?.activity;
  const datasetIds = requestDatasets(url);
  return beginActivity({
    label: hint?.label ?? defaultActivityLabel(path), path, ...(datasetIds.length ? { datasetIds } : {}),
    ...(hint?.tag ? { tag: hint.tag } : {}),
    ...(hint?.scope?.length ? { scope: hint.scope } : {}),
    ...(parent ? { parent } : {}),
  });
}

/** Strip the options native fetch doesn't know. */
function nativeInit(init?: TrackedRequestInit): RequestInit | undefined {
  if (!init) return init;
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  const { activity: _activity, onReadProgress: _progress, ...rest } = init as TrackedRequestInit & { onReadProgress?: unknown };
  return rest;
}

/** A response nobody reads within this long after its headers ends its activity (a status check, a stream read
 * by getReader, which the body hold cannot see). */
export const BODY_GRACE_MS = 1000;
const BODY_METHODS = ['json', 'text', 'arrayBuffer', 'blob', 'formData'] as const;

/** Keep the request's activity until its body is read (json/text/… on it or a clone settles), so a slow download
 * still shows feedback after its headers arrive. */
export function holdUntilBody(response: Response, handle: ActivityHandle | null): Response {
  if (!handle) return response;
  let pending = 0;
  let used = false;
  const grace = setTimeout(() => { if (!used) handle.end(); }, BODY_GRACE_MS);
  const patch = (r: Response): Response => {
    try {
      for (const m of BODY_METHODS) {
        const original = (r as unknown as Record<string, unknown>)[m];
        if (typeof original !== 'function') continue;
        Object.defineProperty(r, m, { configurable: true, writable: true, value: (...args: unknown[]) => {
          used = true; clearTimeout(grace); pending += 1;
          return (original as (...a: unknown[]) => Promise<unknown>).apply(r, args)
            .finally(() => { pending -= 1; if (pending === 0) handle.end(); });
        } });
      }
      const clone = (r as unknown as Record<string, unknown>).clone;
      if (typeof clone === 'function') {
        Object.defineProperty(r, 'clone', { configurable: true, writable: true,
          value: () => patch((clone as () => Response).apply(r)) });
      }
    } catch {
      // A response that cannot be patched: its headers were the request.
      clearTimeout(grace); handle.end();
    }
    return r;
  };
  return patch(response);
}

/** fetch with loading feedback: an activity from the call until its body is read (or BODY_GRACE_MS unread). */
export async function trackedFetch(input: RequestInfo | URL, init?: TrackedRequestInit): Promise<Response> {
  const handle = beginRequestActivity(input, init);
  let response: Response;
  try { response = await fetch(input, nativeInit(init)); }
  catch (error) { handle?.end(); throw error; }
  return holdUntilBody(response, handle);
}

/** The raw fetch for requests that must not be listed (keepalive DELETEs on unload, beacons). */
export function untrackedFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  return fetch(input, init);
}
