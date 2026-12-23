/**
 * A window's part in its workspace's read settings (3.1.5).
 *
 * The quality filters, legacy layer inference and read-end footprint setting are one per workspace on the server,
 * shared by every window open on it.
 *
 * - Joining: on its first sync a page sends its values to /api/read_settings/join; the server keeps a value a client
 *   already set (the page adopts it: ``adopted``) or applies the page's, in one step, so another window's value is
 *   never replaced. A join that fails is retried, then shown as a warning; it never sends the page's defaults over
 *   the workspace's.
 * - Explicit writes since the page loaded (a session file, a link or crash recovery through setState; an edit or the
 *   Jupyter bridge through the store's setters) are counted (useExplicitWrites): a page with one sends it instead of
 *   adopting the server's, and an explicit write is sent even when it equals what the page already had.
 * - Following other windows: the server counts changes (its revision). checkServerReadSettings (on focus, on
 *   becoming visible, on a poll: useReadSettingsWatch) compares it with the revision this page last saw in full; when
 *   another window changed the settings, every sync hook adopts the server's values and this page's loaded reads and
 *   confirmed settings are invalidated (even when the values came back to this page's: reads loaded in between were
 *   built under the other ones). Never while a write of this page is out, or while this page has foreground
 *   requests out (a scan, a filter, a refill or an export runs under one set of settings).
 */
import { create } from 'zustand';
import { fetchApiResponse, readIdleToken } from '../api/sharedFetch';
import { invalidateFilterRequests } from '../utils/filterRequests';
import { clearLoadedReadRegions } from '../api/loadedReadRegion';
import { useBrowserStore } from '../stores/browserStore';
import { getWorkspaceGeneration, WORKSPACE_GENERATION_HEADER } from '../features/checkpoints/workspaceGeneration';

export type ReadSetting = 'quality_filters' | 'legacy_layer_inference' | 'read_end_footprints';

/** Explicit writes of each setting since the page loaded (hooks depend on these, to send an explicit write). */
export const useExplicitWrites = create<Record<ReadSetting, number>>(
  () => ({ quality_filters: 0, legacy_layer_inference: 0, read_end_footprints: 0 }));
let quiet = 0;

function countWrite(setting: ReadSetting): void {
  useExplicitWrites.setState(s => ({ [setting]: s[setting] + 1 }) as Partial<Record<ReadSetting, number>>);
}

(function countExplicitWrites() {
  const original = useBrowserStore.setState;
  const counted = ((partial: unknown, replace?: unknown) => (original as any)((state: any) => {
    const next = typeof partial === 'function' ? (partial as (s: unknown) => unknown)(state) : partial;
    // An updater that hands back the state unchanged (an internal no-op) writes nothing.
    if (!quiet && next && typeof next === 'object' && next !== state) {
      const n = next as Record<string, any>;
      if ('legacyLayerInference' in n || 'legacyNucMinSize' in n) countWrite('legacy_layer_inference');
      if ('hideShortEndFootprints' in n) countWrite('read_end_footprints');
      if ('activeColormap' in n && n.activeColormap?.qualityFilters !== state?.activeColormap?.qualityFilters) {
        countWrite('quality_filters');
      }
    }
    return next;
  }, replace)) as typeof original;
  useBrowserStore.setState = counted;
  // The store's own setters (sidebar edits, the Jupyter bridge) are explicit too.
  const actions: Array<[string, ReadSetting]> = [['setQualityFilters', 'quality_filters'], ['loadColormap', 'quality_filters'],
    ['setLegacyLayerInference', 'legacy_layer_inference'], ['setLegacyNucMinSize', 'legacy_layer_inference'],
    ['setHideShortEndFootprints', 'read_end_footprints']];
  const wrapped: Record<string, unknown> = {};
  for (const [name, setting] of actions) {
    const action = (useBrowserStore.getState() as any)[name];
    if (typeof action !== 'function') continue;
    wrapped[name] = (...args: unknown[]) => {
      if (!quiet) countWrite(setting);
      return action(...args);
    };
  }
  quiet++;
  try { original(wrapped as any); } finally { quiet--; }
})();

/** How many explicit writes a setting has had since the page loaded. */
export function explicitWrites(setting: ReadSetting): number {
  return useExplicitWrites.getState()[setting];
}

/** Set the store without counting it as an explicit write (the page adopting the server's value). */
export function adoptIntoStore(update: Parameters<typeof useBrowserStore.setState>[0]): void {
  quiet++;
  try { useBrowserStore.setState(update); } finally { quiet--; }
}

// --- Writes and the server's revision -------------------------------------------------------------------------------
let inflight = 0;
let writeGeneration = 0;
/** The revision this page last saw the settings at in full (null: none yet; the page's own first answers set it). */
let baseline: number | null = null;
/** Revisions this page's own writes made (answers with changed). A revision after ``baseline`` that isn't one of
 *  these was another window's change. */
const ownChanges = new Set<number>();
/** Moves on with every write of this page and every adoption: results computed under older settings (a peak or
 *  graph scan in flight) are stale (utils/peakScanScope). */
let epoch = 0;
export function readSettingsEpoch(): number { return epoch; }

function noteAnswer(answer: any): void {
  const revision = answer?.revision;
  if (typeof revision !== 'number' || !Number.isFinite(revision)) return;
  // A join answers per setting; a POST for itself.
  const changed = answer.changed === true || ['quality_filters', 'legacy_layer_inference', 'read_end_footprints']
    .some(k => answer?.[k]?.changed === true);
  if (changed) ownChanges.add(revision);
  const before = changed ? revision - 1 : revision;
  if (baseline === null || before < baseline) baseline = before;
}

let restoreEpoch = 0;

export function readSettingsRestoreEpoch(): number {
  return restoreEpoch;
}

export function hasPendingReadSettingsWrites(): boolean {
  return inflight > 0;
}

/** Run writes of one setting in the order made (a later answer never lands under an earlier one).
 *  Writes queued before a checkpoint/session restore are cancelled before hitting the server. */
export function serialWrites(): (write: () => Promise<Response>) => Promise<Response> {
  let chain: Promise<unknown> = Promise.resolve();
  return write => {
    const queuedRestoreEpoch = restoreEpoch;
    const queuedWsGen = getWorkspaceGeneration();
    const guarded = () => {
      if (restoreEpoch !== queuedRestoreEpoch || (queuedWsGen !== null && getWorkspaceGeneration() !== queuedWsGen)) {
        return Promise.resolve(new Response(JSON.stringify({ error: 'workspace_replaced' }), { status: 409 }));
      }
      return write();
    };
    const run = chain.then(guarded, guarded);
    chain = run.catch(() => undefined);
    return run;
  };
}

/** A read-setting write (POST, or a join) from this page; its answer's revision is noted as this page's own.
 *  Carries X-FiberBrowser-Workspace-Generation and aborts cleanly if a restore superseded the originating epoch. */
export async function settingsWrite(
  path: string,
  body: unknown,
  origin?: { restoreEpoch?: number; workspaceGeneration?: number | null; signal?: AbortSignal },
): Promise<Response> {
  const originEpoch = origin?.restoreEpoch ?? restoreEpoch;
  const originGen = origin?.workspaceGeneration !== undefined ? origin.workspaceGeneration : getWorkspaceGeneration();
  if (restoreEpoch !== originEpoch || (originGen !== null && getWorkspaceGeneration() !== originGen)) {
    return new Response(JSON.stringify({ error: 'workspace_replaced' }), { status: 409 });
  }
  inflight++;
  writeGeneration++;
  epoch++;
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (originGen !== null) headers[WORKSPACE_GENERATION_HEADER] = String(originGen);
    const response = await fetchApiResponse(path, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      ...(origin?.signal ? { signal: origin.signal } : {}),
    });
    if (response.ok && restoreEpoch === originEpoch) {
      try { noteAnswer(await response.clone().json()); } catch { /* no body: nothing to note */ }
    }
    return response;
  } finally {
    inflight--;
  }
}

/** Whether the workspace moved from ``baseline`` to ``revision`` by anything but this page's own writes. */
function foreignChange(revision: number): boolean {
  if (baseline === null) return false;
  if (revision < baseline) return true;  // a restarted server
  for (let r = baseline + 1; r <= revision; r++) if (!ownChanges.has(r)) return true;
  return false;
}

export interface ServerReadSettings {
  revision: number;
  quality_filters?: { filters?: Array<{ layer?: unknown; quality_name?: unknown; min_value?: unknown }>; set?: boolean };
  legacy_layer_inference?: { enabled?: boolean; nuc_min_size?: number; set?: boolean };
  read_end_footprints?: { hide_short?: boolean; set?: boolean };
  /** Internal marker: settings already committed by a checkpoint or session restore on the server. */
  _restored?: boolean;
}
/** A sync hook's adoption: takes its setting's server value, answers whether this page's value changed.
 *  ``invalidate``: the workspace changed since this page last saw it (its confirmed state moves on regardless). */
type Listener = (settings: ServerReadSettings, invalidate: boolean) => boolean;
const listeners = new Set<Listener>();

export function onServerReadSettings(listener: Listener): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export const JOIN_FAILED_MESSAGE = "Couldn't read this workspace's read filters; using this window's until the server answers.";
let recovering = false;
let checking = false;

/** Compare the server's read-settings revision with this page's; adopt another window's change (see the module
 *  comment). Answers whether this page adopted anything. Busy (a write, a read or analysis request, an export out):
 *  asked again shortly, a few times, then at the next focus or poll. */
export async function checkServerReadSettings(retries = 3, retryMs = 400): Promise<boolean> {
  for (let attempt = 0; ; attempt++) {
    const outcome = await checkOnce();
    if (outcome !== 'busy') return outcome === 'adopted';
    if (attempt >= retries) return false;
    await new Promise(resolve => setTimeout(resolve, retryMs));
  }
}

function busy(): boolean {
  return inflight > 0 || useBrowserStore.getState().exportInProgress === true;
}

async function checkOnce(): Promise<'adopted' | 'same' | 'busy'> {
  if (checking || listeners.size === 0) return 'same';
  if (busy()) return 'busy';
  const idle = readIdleToken();
  if (idle === undefined) return 'busy';  // reads or analyses out: they run under the settings they started with
  checking = true;
  const generation = writeGeneration;
  try {
    // Low priority: a poll is not foreground activity (sharedFetch idle tokens).
    const response = await fetchApiResponse('/api/read_settings', { priority: 'low' } as RequestInit);
    if (!response.ok) return 'same';
    const body = await response.json() as ServerReadSettings;
    if (typeof body?.revision !== 'number') return 'same';
    if (busy() || writeGeneration !== generation || readIdleToken() !== idle) return 'busy';
    const invalidate = foreignChange(body.revision);
    const first = baseline === null;
    if (!invalidate && !first && !recovering) {
      baseline = body.revision;
      return 'same';
    }
    baseline = body.revision;
    for (const r of [...ownChanges]) if (r <= body.revision) ownChanges.delete(r);
    let changed = false;
    quiet++;
    try { listeners.forEach(listener => { changed = listener(body, invalidate) || changed; }); } finally { quiet--; }
    if (changed || invalidate) {
      epoch++;
      invalidateFilterRequests();  // a read filter in flight was computed under the old settings
      clearLoadedReadRegions();
      useBrowserStore.getState().triggerRefresh();
    }
    if (recovering) {
      recovering = false;
      if (useBrowserStore.getState().error === JOIN_FAILED_MESSAGE) useBrowserStore.getState().setError(null);
    }
    return changed || invalidate ? 'adopted' : 'same';
  } catch {
    return 'same';  // a poll: the next one asks again
  } finally {
    checking = false;
  }
}

/** A join that failed: a visible, non-modal warning (the browser's error banner); the next check takes the server's
 *  settings once it answers, and clears it. */
export function warnJoinFailed(): void {
  recovering = true;
  if (useBrowserStore.getState().error !== JOIN_FAILED_MESSAGE) useBrowserStore.getState().setError(JOIN_FAILED_MESSAGE);
}

export const READ_SETTINGS_POLL_MS = 5000;
export const JOIN_RETRIES = 3;
export const JOIN_ATTEMPT_TIMEOUT_MS = 5_000;

/** Join one setting: the server's answer for it, or null when every attempt failed (warned).
 *  Stops retrying immediately if a checkpoint/session restore supersedes the originating epoch. */
export async function joinReadSetting<T>(setting: ReadSetting, value: unknown, retries = JOIN_RETRIES,
  delayMs = 1000, attemptTimeoutMs = JOIN_ATTEMPT_TIMEOUT_MS): Promise<(T & { adopted?: boolean; changed?: boolean }) | null> {
  const originEpoch = restoreEpoch;
  const originGen = getWorkspaceGeneration();
  for (let attempt = 0; attempt <= retries; attempt++) {
    if (restoreEpoch !== originEpoch || (originGen !== null && getWorkspaceGeneration() !== originGen)) {
      return null;
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), attemptTimeoutMs);
    try {
      const response = await settingsWrite('/api/read_settings/join', { [setting]: value }, {
        restoreEpoch: originEpoch,
        workspaceGeneration: originGen,
        signal: controller.signal,
      });
      if (response.status === 409) return null;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      if (restoreEpoch !== originEpoch) return null;
      const answer = (await response.json())?.[setting];
      if (answer && typeof answer === 'object') return answer;
      throw new Error('no answer for the setting');
    } catch (error) {
      if (restoreEpoch !== originEpoch) return null;
      if (attempt === retries) {
        console.error(`Could not join the workspace's ${setting}:`, error);
        warnJoinFailed();
        return null;
      }
      await new Promise(resolve => setTimeout(resolve, delayMs * (attempt + 1)));
    } finally {
      clearTimeout(timer);
    }
  }
  return null;
}

/**
 * Adopt confirmed server read settings returned by a checkpoint or session restore without
 * counting them as explicit client writes or sending stale values back to the server.
 * Increments `restoreEpoch` to cancel any queued writes or join retries from the replaced workspace.
 */
export function adoptRestoredReadSettings(server: ServerReadSettings | null | undefined): void {
  if (!server || typeof server !== 'object' || typeof server.revision !== 'number') return;
  restoreEpoch++;
  baseline = server.revision;
  ownChanges.clear();
  epoch++;
  const payload: ServerReadSettings = { ...server, _restored: true };
  quiet++;
  try {
    listeners.forEach(listener => { listener(payload, true); });
  } finally {
    quiet--;
  }
}

/** Tests: start as a page that has just loaded. */
export function resetExplicitWritesForTests(): void {
  useExplicitWrites.setState({ quality_filters: 0, legacy_layer_inference: 0, read_end_footprints: 0 });
  baseline = null;
  ownChanges.clear();
  recovering = false;
}
