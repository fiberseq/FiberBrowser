/**
 * A sort waits for the refill pass of its panels (3.1.5). Hiding clusters starts a pass (useClusterRefill) that
 * relabels the panel's whole working set; a sort sent before it lands orders only the fit's members, and then either
 * is discarded when the pass replaces the labels (sortStateStillCurrent) or leaves the reads the pass added unsorted.
 * So a Sort clicked while a pass is pending waits for it, and sorts the labels the panel will show.
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { refillIsCurrent } from './clusterRefill';
import { qualityGate, refillRequestKey } from './useClusterRefill';
import type { HiddenReads } from '../../utils/panelDisplayScope';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { sameDatasetIntent } from '../../utils/progressiveAnalysis';

/** The longest a sort waits for a pass (a pass that failed stays pending): then it reports and sorts nothing. */
export const SORT_REFILL_WAIT_MS = 300_000;

/** The panels (state keys) among `keys` whose refill pass has not landed yet. Pure. */
export function refillPendingKeys(s: BrowserState, keys: readonly string[], hidden: HiddenReads,
  revision = useConfirmedQualityFilters.getState().revision): string[] {
  // Pending whatever the settings confirmation says: an unconfirmed write delays the pass, it does not cancel it.
  const gate = { ...qualityGate(s), revision, ready: true };
  const currentQuality = shownQualityKey(s);
  return keys.filter(key => {
    const requestKey = refillRequestKey(s, key, hidden, gate);
    return requestKey != null && !refillIsCurrent(s.clusterRefillInfo?.[key], requestKey, s.clusterAssignments[key], currentQuality);
  });
}

/** How long a pass that stopped running without landing has to land before the wait reports it failed (its result
 * is applied just after its running mark is cleared). */
export const REFILL_FAILED_GRACE_MS = 1500;

export type RefillWait = 'landed' | 'stopped' | 'timeout' | 'failed';

/**
 * Waits until none of `keys` has a pending pass ('landed'; also when none was pending), `stop()` says the sort no
 * longer applies ('stopped'), a pass for them ran and ended without landing ('failed'), or `timeoutMs` passes
 * ('timeout'). On 'failed' and 'timeout' the caller reports it and sorts nothing.
 */
export function waitForRefill(keys: readonly string[], stop: () => boolean,
  timeoutMs = SORT_REFILL_WAIT_MS): Promise<RefillWait> {
  const pending = () => refillPendingKeys(useBrowserStore.getState(),
    keys, useReadActionsStore.getState().excludedReadIds as HiddenReads).length > 0;
  const running = () => keys.some(k => k in (useBrowserStore.getState().clusterRefillRunning ?? {}));
  if (!pending()) return Promise.resolve('landed');
  return new Promise(resolve => {
    let done = false;
    let sawRunning = running();
    let failing: ReturnType<typeof setTimeout> | null = null;
    const unsubs: Array<() => void> = [];
    const finish = (how: RefillWait) => {
      if (done) return;
      done = true;
      if (failing) clearTimeout(failing);
      for (const u of unsubs.splice(0)) u();
      resolve(how);
    };
    const check = () => {
      if (stop()) return finish('stopped');
      if (!pending()) return finish('landed');
      if (running()) {
        sawRunning = true;
        if (failing) { clearTimeout(failing); failing = null; }
      } else if (sawRunning && !failing) {
        // Its pass ended without landing (failed, or replaced by one about to start): failed unless one lands or
        // starts meanwhile.
        failing = setTimeout(() => { failing = null; if (!done && pending() && !running()) finish(stop() ? 'stopped' : 'failed'); },
          REFILL_FAILED_GRACE_MS);
      }
    };
    unsubs.push(useBrowserStore.subscribe(check), useReadActionsStore.subscribe(check), useConfirmedQualityFilters.subscribe(check));
    // (A newer Sort supersedes this one without a store change.)
    const poll = setInterval(check, 250);
    const timer = setTimeout(() => finish('timeout'), timeoutMs);
    unsubs.push(() => clearInterval(poll), () => clearTimeout(timer));
  });
}

/** What a sort read when it was asked and must still hold once its wait is over: the view and panels, the read
 * policy, the peaks and selections it sorts by, the undo position. */
const SORT_INTENT: Array<keyof BrowserState> = ['chrom', 'start', 'end', 'selectedDatasets',
  'spanningOnly', 'analysisSampleSeed', 'selectedPeaks', 'peakModes', 'selectedGenes',
  'activeClusterTreeNodeId', '_lastRestoreTime'];
/** A panel's part in a sort: which reads it shows and where (not its size or colours). */
const PANEL_SCOPE = ['id', 'datasetId', 'stateKey', 'contentType', 'collapsed', 'viewportOverride', 'genome', 'strand',
  'readSubset', 'liftHap', 'reversed'] as const;
const panelsScope = (s: BrowserState) => s.panels.map(p => PANEL_SCOPE.map(k => (p as unknown as Record<string, unknown>)[k]));
const samePanels = (a: BrowserState, b: BrowserState) => a.panels === b.panels || (a.panels.length === b.panels.length
  && panelsScope(a).every((row, i) => row.every((v, j) => v === panelsScope(b)[i][j])));

/** A target panel's choice of reads: its focused and selected clusters, its read filter, its notebook filter. */
const sameChoice = (before: BrowserState, now: BrowserState, keys: readonly string[]) => keys.every(k => {
  const ds = now.panels.find(p => (p.stateKey ?? p.datasetId) === k)?.datasetId ?? k;
  return before.clusterFocus?.[k] === now.clusterFocus?.[k] && before.selectedClusters?.[k] === now.selectedClusters?.[k]
    && before.filteredReadIds?.[k] === now.filteredReadIds?.[k] && before.jupyterReadFilter?.[ds] === now.jupyterReadFilter?.[ds];
});

/** Why a sort that waited for a pass no longer applies (null: it still does). Pure. `keys`: its panels. */
export function sortWaitInvalidated(before: BrowserState, now: BrowserState, keys: readonly string[] = []): string | null {
  if (SORT_INTENT.some(k => before[k] !== now[k]) || !samePanels(before, now) || !sameDatasetIntent(before.datasets, now.datasets)
    || readPolicyKeyOf(before as never) !== readPolicyKeyOf(now as never) || !sameChoice(before, now, keys)) {
    return 'The view, the read filters or the undo history changed while the hidden clusters were filling, so nothing was sorted. Sort again.';
  }
  return null;
}
