/**
 * Warm the first sort after a refill pass (3.1.5).
 *
 * Hiding clusters relabels the panel from all reads, and the first sort of the focused clusters then has to pull
 * their members out of the whole packed cohort (seconds at 100k reads). Once a pass lands, the browser sends the
 * very sort requests the Sort button would (the chosen sort, and the projection), as server-side warm-ups: they run
 * in the background, yield to every read load and analysis, keep only the server's caches and apply nothing. The
 * user's own sort then finds its reads (and the projection its map) ready.
 */
import { FEATURE_SORT } from '../../utils/featureClustering';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';

/** How long after a pass lands the warm-up waits (the panel's reload and a Sort clicked at once go first). */
export const SORT_WARM_DELAY_MS = 500;

const LAYER_FREE = new Set(['similarity', 'projection']);

/** A warm-up keeps the visible members' reads (decoded) in the server's cache before anyone asked: only for a focused
 * part of the working set, at most this many reads... */
export const SORT_WARM_MAX_MEMBERS = 40_000;
/** ...and at most this share of the panel's working set (hiding one small cluster leaves nearly the whole cohort). */
export const SORT_WARM_MAX_SHARE = 0.5;

/** Whether a landed pass is worth warming: some panel shows a bounded part of its working set. */
export function warmableRefill(s: Pick<BrowserState, 'clusterRefillInfo' | 'clusterAssignments' | 'clusterFocus'>): boolean {
  return Object.entries(s.clusterRefillInfo ?? {}).some(([key, info]) => {
    if (!info?.written || info.written !== s.clusterAssignments[key]) return false;
    const focus = s.clusterFocus?.[key];
    if (!focus?.size) return false;
    let visible = 0;
    for (const label of Object.values(info.written)) if (focus.has(label)) visible += 1;
    const total = Math.max(info.total ?? 0, Object.keys(info.written).length);
    return visible > 0 && visible <= SORT_WARM_MAX_MEMBERS && visible <= total * SORT_WARM_MAX_SHARE;
  });
}

let choice: string | null = null;

/** The Sort selector's current choice (ClusterPanel keeps it locally). */
export function noteSortChoice(value: string | null): void {
  choice = value;
}

export function sortChoice(): string | null {
  return choice;
}

/** The sorts to warm, in order: the chosen one when it is a plain sort (an occupancy layer, footprint counts; not a
 * rule, a sort rule or feature membership, whose definitions the warm-up would have to repeat), then the projection.
 * Similarity only orders cluster centroids of the working set the chosen sort warms. */
export function warmSortChoices(chosen: string | null): string[] {
  const out: string[] = [];
  if (chosen && !LAYER_FREE.has(chosen) && !chosen.includes(':') && chosen !== FEATURE_SORT) out.push(chosen);
  out.push('projection');
  return out;
}

/** The passes whose labels the panels show now, one entry per panel (empty: none). A new entry is a pass that landed. */
export function landedRefillSignature(s: Pick<BrowserState, 'clusterRefillInfo' | 'clusterAssignments'>): string {
  return Object.entries(s.clusterRefillInfo ?? {})
    .filter(([key, info]) => !!info?.written && info.written === s.clusterAssignments[key])
    .map(([key, info]) => `${key}\u0000${info.requestKey}`)
    .sort()
    .join('\u0001');
}

/** Once per landed pass that is worth it (``warmableRefill``; after ``delayMs``), ``warm`` each sort of ``warmSortChoices`` in turn. A newer pass, the
 * clusters shown again (no pass live) or the returned stop aborts the warm-up in progress. */
export function watchRefillLandings(warm: (sortBy: string, signal: AbortSignal) => Promise<unknown>,
  delayMs: number = SORT_WARM_DELAY_MS): () => void {
  let landed = '';
  let seen: unknown[] = [];
  let controller: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const stop = () => { clearTimeout(timer); controller?.abort(); controller = null; };
  const check = (s: BrowserState) => {
    if (seen[0] === s.clusterRefillInfo && seen[1] === s.clusterAssignments) return;
    seen = [s.clusterRefillInfo, s.clusterAssignments];
    const signature = landedRefillSignature(s);
    if (signature === landed) return;
    landed = signature;
    stop();
    if (!signature || !warmableRefill(s)) return;
    const run = new AbortController();
    controller = run;
    timer = setTimeout(async () => {
      for (const sortBy of warmSortChoices(sortChoice() ?? useBrowserStore.getState().sortSelection)) {
        if (run.signal.aborted) return;
        try {
          await warm(sortBy, run.signal);
        } catch { /* a warm-up only fills caches */ }
      }
    }, delayMs);
  };
  check(useBrowserStore.getState());
  const unsubscribe = useBrowserStore.subscribe(check);
  return () => { unsubscribe(); stop(); };
}
