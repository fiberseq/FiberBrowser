/**
 * Shared panel-settling helper for checkpoint capture and restore verification.
 *
 * Waits until visible dataset panels have finished:
 *  - primary read loads (`readTrackStatus.loading`, `[data-read-track-loading]`),
 *  - partial first-paint follow-ups (`[data-read-track-partial]`, `trackFeedStore.svPending`),
 *  - deferred SV summary follow-ups (`canvas[data-copilot-track="reads"][data-read-track-ready]`,
 *    in-flight read/SV requests in `useActivityStore`), and
 *  - post-feed layout shifts (e.g. `SvTrack` / `CoverageTrack` mounting after `trackFeedStore.publish`
 *    and resizing `ReadTrack`, which changes `displayCapacity` and updates `activeReadIds`).
 *
 * When mounted DOM read tracks exist, requires an identical readiness + layout + `activeReadIds`
 * fingerprint across consecutive checks over a short quiet dwell window before settling.
 * In headless store-only unit tests (no mounted DOM read tracks), settles immediately once the
 * store state is ready.
 */
import { useBrowserStore } from '../../stores/browserStore';
import { currentActivities } from '../../stores/activityStore';
import { feedHasCoverage, feedHasSv, useTrackFeedStore } from '../../stores/trackFeedStore';

const READ_ACTIVITY_PATH_RE = /^\/api\/(reads\/compact(_all)?|linked\/reads\/compact|read_sets)$/;
const FULL_VIEW_HIDDEN = '[data-full-view-hidden]';

export interface WaitForPanelsSettledOptions {
  /** Require `readTrackStatus[key]` to exist for every visible target key (true on restore, false on headless capture). */
  requireMountedInStore?: boolean;
  /** Initial yield before first readiness check so React commits newly mounted/updated tracks (ms). */
  initialYieldMs?: number;
  /** Minimum continuous quiet dwell with an identical fingerprint when DOM tracks are mounted (ms). */
  quietDwellMs?: number;
  /** Minimum consecutive matching readiness checks across the quiet dwell window. */
  minStableChecks?: number;
  /** Poll interval between readiness checks (ms). */
  pollMs?: number;
}

function hashIds(ids: string[]): string {
  // Fast FNV-1a 32-bit hash over ordered IDs + length + boundary IDs so any count,
  // membership, or ordering change produces a distinct fingerprint.
  let h = 2166136261 >>> 0;
  for (let i = 0; i < ids.length; i++) {
    const s = ids[i];
    for (let j = 0; j < s.length; j++) {
      h ^= s.charCodeAt(j);
      h = Math.imul(h, 16777619) >>> 0;
    }
    h ^= 0;
    h = Math.imul(h, 16777619) >>> 0;
  }
  const first = ids.length > 0 ? ids[0] : '';
  const last = ids.length > 0 ? ids[ids.length - 1] : '';
  return `${ids.length}:${h.toString(16)}:${first}:${last}`;
}

function visibleDomTracks(): Map<string, HTMLElement> {
  const byKey = new Map<string, HTMLElement>();
  if (typeof document === 'undefined') return byKey;
  const nodes = document.querySelectorAll<HTMLElement>('[data-read-track-state-key]');
  for (const el of nodes) {
    if (el.closest(FULL_VIEW_HIDDEN)) continue;
    const key = el.dataset.readTrackStateKey;
    if (key) byKey.set(key, el);
  }
  return byKey;
}

function hasPendingReadActivity(targetDatasetIds: Set<string>): boolean {
  const activities = currentActivities();
  for (const a of Object.values(activities)) {
    if (!a || a.source === 'server' || a.id.startsWith('srv:')) continue;
    const isReadPath = typeof a.path === 'string' && READ_ACTIVITY_PATH_RE.test(a.path);
    if (a.tag !== 'readtrack' && !isReadPath) continue;
    if (a.datasetIds && a.datasetIds.length > 0 && !a.datasetIds.some(id => targetDatasetIds.has(id))) {
      continue;
    }
    return true;
  }
  return false;
}

function sameViewport(
  a: { chrom?: string; start?: number; end?: number },
  b: { chrom: string; start: number; end: number },
): boolean {
  return (
    a.chrom === b.chrom
    && typeof a.start === 'number'
    && typeof a.end === 'number'
    && Math.floor(a.start) === Math.floor(b.start)
    && Math.ceil(a.end) === Math.ceil(b.end)
  );
}

function computeSettledFingerprint(
  panelKeys: string[],
  requireMountedInStore: boolean,
): { fingerprint: string; hasDomTracks: boolean } | null {
  const st = useBrowserStore.getState();
  const statuses = st.readTrackStatus ?? {};
  const feeds = useTrackFeedStore.getState().byStateKey;
  const domTracks = visibleDomTracks();
  const hasDomTracks = domTracks.size > 0;

  const targetDatasetIds = new Set<string>();
  const activePanels: Array<{
    key: string;
    datasetId: string;
    vp: { chrom: string; start: number; end: number };
  }> = [];

  for (const key of panelKeys) {
    const panel = st.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === key);
    if (!panel || !panel.datasetId || panel.collapsed) continue;
    if (st.fullViewPanelId && panel.id !== st.fullViewPanelId) continue;
    const vp = panel.viewportOverride
      ? {
          chrom: panel.viewportOverride.chrom,
          start: Math.floor(panel.viewportOverride.start),
          end: Math.ceil(panel.viewportOverride.end),
        }
      : { chrom: st.chrom, start: st.start, end: st.end };
    targetDatasetIds.add(panel.datasetId);
    activePanels.push({ key, datasetId: panel.datasetId, vp });
  }

  if (activePanels.length === 0) {
    return { fingerprint: 'empty', hasDomTracks: false };
  }

  // Wait for any in-flight read-track / first-paint full-set / deferred SV summary request.
  if (hasPendingReadActivity(targetDatasetIds)) {
    return null;
  }

  // Also check any global loading/partial DOM flags on mounted tracks.
  if (hasDomTracks && typeof document !== 'undefined') {
    for (const el of domTracks.values()) {
      const k = el.dataset.readTrackStateKey ?? '';
      if (!activePanels.some(p => p.key === k)) continue;
      if (el.dataset.readTrackLoading === 'true') return null;
      if (el.dataset.readTrackPartial === 'true') return null;
      if (el.dataset.readTrackError) return null;
    }
  }

  const parts: string[] = [];
  for (const { key, vp } of activePanels) {
    const t = statuses[key] as {
      loading?: boolean;
      stale?: boolean;
      fetchFailed?: boolean;
      chrom?: string;
      start?: number;
      end?: number;
      displayed?: number;
    } | undefined;

    if (!t) {
      if (requireMountedInStore || hasDomTracks) return null;
    } else {
      if (t.loading || t.stale || t.fetchFailed) return null;
      if (!sameViewport(t, vp)) return null;
    }

    const active = st.activeReadIds?.[key];
    if (t || requireMountedInStore || hasDomTracks) {
      if (!Array.isArray(active)) return null;
      if (t && typeof t.displayed === 'number' && t.displayed > 0 && active.length === 0) return null;
    }

    const feed = feeds[key];
    if (feed) {
      if (feed.svPending) return null;
      if (!sameViewport({ chrom: feed.dataChrom, start: feed.dataStart, end: feed.dataEnd }, vp)) return null;
    }

    let domPart = '';
    if (hasDomTracks) {
      const el = domTracks.get(key);
      if (!el) return null;
      const canvas = el.querySelector<HTMLCanvasElement>('canvas[data-copilot-track="reads"]');
      if (!canvas || canvas.dataset.readTrackReady !== 'true') return null;
      const renderCount = el.dataset.readTrackRenderCount ?? '';
      const fetchCount = el.dataset.readTrackFetchCount ?? '';
      const parsedRenderCount = Number(renderCount);
      if (Number.isFinite(parsedRenderCount) && parsedRenderCount > 0 && (!Array.isArray(active) || active.length === 0)) {
        return null;
      }
      const rectH = Math.round(el.getBoundingClientRect().height);
      const canvasH = canvas ? canvas.height : 0;
      domPart = `|rc=${renderCount}|fc=${fetchCount}|rh=${rectH}|ch=${canvasH}`;
    }

    const feedBits = (feedHasSv(feed) ? 1 : 0) | (feedHasCoverage(feed) ? 2 : 0);
    parts.push(`${key}=${Array.isArray(active) ? hashIds(active) : 'na'}|fb=${feedBits}${domPart}`);
  }

  return { fingerprint: parts.join(';'), hasDomTracks };
}

async function yieldFrames(delayMs: number): Promise<void> {
  if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
    await new Promise<void>(resolve =>
      window.requestAnimationFrame(() => window.requestAnimationFrame(() => resolve())),
    );
  }
  if (delayMs > 0) {
    await new Promise<void>(resolve => setTimeout(resolve, delayMs));
  }
}

export async function waitForPanelsSettled(
  panelKeys: string[],
  timeoutMs: number,
  options: WaitForPanelsSettledOptions = {},
): Promise<boolean> {
  if (panelKeys.length === 0) return true;
  const {
    requireMountedInStore = true,
    initialYieldMs = 150,
    quietDwellMs = 250,
    minStableChecks = 3,
    pollMs = 60,
  } = options;

  const hasLiveDomOrRestore = requireMountedInStore || visibleDomTracks().size > 0
    || Object.keys(useBrowserStore.getState().readTrackStatus ?? {}).length > 0;
  if (hasLiveDomOrRestore && typeof document !== 'undefined') {
    await yieldFrames(initialYieldMs);
  }

  const deadline = Date.now() + Math.max(0, timeoutMs);
  let stableFp: string | null = null;
  let stableSince = 0;
  let stableChecks = 0;

  while (true) {
    const snap = computeSettledFingerprint(panelKeys, requireMountedInStore);
    if (snap) {
      if (!snap.hasDomTracks) {
        // Headless store-only environment (unit tests without mounted ReadTrack DOM):
        // settle immediately once store state is ready.
        return true;
      }
      const now = Date.now();
      if (snap.fingerprint === stableFp) {
        stableChecks += 1;
        if (stableChecks >= minStableChecks && now - stableSince >= quietDwellMs) {
          return true;
        }
      } else {
        stableFp = snap.fingerprint;
        stableSince = now;
        stableChecks = 1;
      }
    } else {
      stableFp = null;
      stableSince = 0;
      stableChecks = 0;
    }

    if (Date.now() >= deadline) {
      return false;
    }
    await new Promise<void>(resolve => setTimeout(resolve, pollMs));
  }
}
