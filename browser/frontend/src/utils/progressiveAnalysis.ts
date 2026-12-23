import { create } from 'zustand';
import { useBrowserStore, type BrowserState } from '../stores/browserStore';
import { matchesExactId, shownBy } from './panelDisplayScope';
import { captureRunViews, runViewsStillCurrent } from './panelRunScope';
import { sortStateStillCurrent } from './sortScope';
import { readPolicyKeyOf } from './readPolicyKey';
import { dynamicFitCohortKey } from './dynamicClusterCohort';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';

type Kind = 'cluster' | 'sort';
type Progress = { kind: Kind; text: string; refining: boolean };
export const useAnalysisProgress = create<{
  progress: Progress | null;
  activeKind: Kind | null;
  clusteringBusy: boolean;
}>(() => ({ progress: null, activeKind: null, clusteringBusy: false }));
export function setClusteringBusy(busy: boolean): void {
  if (useAnalysisProgress.getState().clusteringBusy !== busy) {
    useAnalysisProgress.setState({ clusteringBusy: busy });
  }
}
export function isClusteringBusy(): boolean {
  const s = useAnalysisProgress.getState();
  return s.clusteringBusy || s.activeKind === 'cluster';
}
let active: { cancel: () => void } | null = null;
export function cancelProgressiveAnalysis() { active?.cancel(); }
/** The preview/refinement run now in progress (identity; null: none). */
export function activeProgressiveRun(): object | null { return active; }

/** What the progress line says when a run is stopped (`locus`: a panel it ran for moved meanwhile). */
export function stoppedText(kind: Kind, refining: boolean, reason?: 'locus' | 'changed'): string {
  if (reason === 'changed') {
    const again = kind === 'cluster' ? 'Cluster again.' : 'Sort again.';
    return refining
      ? `Refinement stopped: the clusters, filters, read order or settings changed, so the result shown is the preview. ${again}`
      : `Stopped: the clusters, filters, read order or settings changed before it finished, so nothing was applied. ${again}`;
  }
  if (reason === 'locus') {
    const again = kind === 'cluster' ? 'Cluster again here.' : 'Sort again here.';
    return refining
      ? `Refinement stopped: the locus changed, so the result shown is the preview. ${again}`
      : `Stopped: the locus changed before it finished, so nothing was applied. ${again}`;
  }
  return refining ? 'Full refinement stopped; the previous result was a preview.' : 'Run stopped before completion.';
}

/** Intersect the display with an optional full scope; an empty display stays empty.
 * When `exact` is true (focused/branched/subcluster parent scope), preserve exact identity
 * without suffix stripping so sibling reads (e.g. `r`, `r_2` alongside `r_1`) are never admitted
 * into progressive previews (Round 34 M1). */
export function displayedScope(
  ids: string[] | undefined,
  full?: string[],
  aliasKeys?: Record<string, string[]>,
  exact = false,
): string[] {
  const allowed = full === undefined ? null : new Set(full);
  // By identity: use single-level non-sibling ordinary matching (shownBy) when not exact so
  // numeric siblings (e.g. r_2 under filter r_1) are never frozen as exact displayed reads
  // (Round 36 H6), and matchesExactId when exact (focused/branched/subcluster parent scope).
  return [...new Set(ids ?? [])].filter(id => {
    if (!allowed) return true;
    const extra = aliasKeys && Object.prototype.hasOwnProperty.call(aliasKeys, id) ? aliasKeys[id] : undefined;
    if (exact) {
      // Exact mode: match the row identity itself (matchesExactId already matches record keys
      // and graph-primary keys in both directions), and only check non-lift-record aliases
      // directly in allowed so sibling linear placements sharing a lift-record:v1 alias never
      // cross-match each other (Round 37 H7 / Round 38 M11).
      return matchesExactId(allowed, id)
        || Boolean(Array.isArray(extra) && extra.some(k => !k.startsWith('lift-record:v1 ') && allowed.has(k)));
    }
    // Ordinary mode: likewise skip derived lift-record:v1 aliases in extra so an ordinary
    // restriction naming one linear placement (chain0) never cross-matches sibling chain1 via
    // their shared record key, while still matching when allowed explicitly contains the record
    // key or graph primary (Round 38 M11).
    return shownBy(allowed, id)
      || Boolean(Array.isArray(extra) && extra.some(k => !k.startsWith('lift-record:v1 ') && shownBy(allowed, k)));
  });
}

/** Wait for every target's display (a panel that finished loading with 0 reads at this view counts as ready;
 *  any mounted panel still loading, stale, or failed blocks preview); skip a duplicate fit when every non-empty
 *  panel's full scope is already drawn. */
export function needsDisplayPreview(
  windows: Array<{ shown: string[]; full?: string[]; loadedEmpty?: boolean; ready?: boolean }>,
): boolean {
  return windows.length > 0
    && windows.every(view => view.ready !== false)
    && windows.some(view => view.shown.length > 0)
    && windows.every(view => view.shown.length > 0 || Boolean(view.loadedEmpty))
    && windows.some(view => view.shown.length > 0
      && (view.full === undefined || new Set(view.full).size > new Set(view.shown).size));
}

/** Fields of a dataset the server refreshes as its outputs change (nucleosome layers, regularity tiles, patches, the
 * patch lane's geometry labels): a display refetch or relabel, not a change of intent. */
export const REFRESHED_DATASET_FIELDS = new Set(['source_identity', 'regularity_identity', 'patch_labels_identity',
  'available_layers', 'derived_layers']);

/** The same datasets with the same settings, whatever outputs the server added meanwhile. */
export function sameDatasetIntent(a: BrowserState['datasets'], b: BrowserState['datasets']): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  return a.every((x, i) => {
    const y = b[i];
    if (x === y) return true;
    const keys = new Set([...Object.keys(x), ...Object.keys(y)]);
    for (const k of keys) {
      if (REFRESHED_DATASET_FIELDS.has(k)) continue;
      if ((x as unknown as Record<string, unknown>)[k] !== (y as unknown as Record<string, unknown>)[k]) return false;
    }
    return true;
  });
}

/** One preview/refinement owns its original scope until user intent changes.
 * Display refetches are allowed. Navigation, filters, selection, edits, restore,
 * or a newer operation abort network work and prevent stale publication.
 */
/** A sort warm-up's stand-in for a run (3.1.5, features/clusterRefill/sortWarm.ts): it takes no turn (a user's
 * analysis is never stopped by it), shows no progress and commits nothing; only its signal stops it. */
export function warmRun(signal: AbortSignal) {
  return {
    signal,
    current: () => !signal.aborted,
    cancel: (_reason?: 'locus' | 'changed') => {},
    commit: (_apply: () => void) => false,
    refine: () => {},
    complete: () => {},
    dispose: () => {},
  };
}

/** The complete list of clustering/analysis input fields shared between live progressive
 * cancellation and post-commit reconciliation (Round 22 H2). */
export const ANALYSIS_INPUT_GLOBAL_KEYS: ReadonlyArray<keyof BrowserState> = [
  'activeClusterTreeNodeId', 'spanningOnly',
  'minFootprints', 'analysisSampleCount', 'analysisSampleSeed', 'clusterK', 'clusterMethod',
  'clusterResolution', 'clusterFeatureRules', 'subnucleosomalThreshold', 'accessibilityThreshold',
  'selectedPeaks', 'peakModes', 'peaksByRule', 'selectedGenes', 'selectedFeatures', 'clusterPeakMode',
  'selectedDatasets', 'datasets', 'clusterGroupLabels', 'clusterTreeNodes', 'clusterPreparationCount',
];

/** Value equality for analysis/clustering input fields so compatible navigation that
 * replaces empty collections (e.g. ``selectedGenes``, ``clusterTreeNodes``,
 * ``clusterGroupLabels``) with fresh empty references does not falsely discard a committed fit (Round 23 M1). */
function sameAnalysisInputValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a == null || b == null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (a instanceof Set && b instanceof Set) {
    if (a.size !== b.size) return false;
    for (const v of a) if (!b.has(v)) return false;
    return true;
  }
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!sameAnalysisInputValue(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (const k of keysA) {
    if (!Object.prototype.hasOwnProperty.call(objB, k)) return false;
    if (!sameAnalysisInputValue(objA[k], objB[k])) return false;
  }
  return true;
}

/** Whether every clustering/analysis input and read policy matches ``expected`` (compatible
 * navigation/view changes are validated separately via runViewsStillCurrent). */
export function analysisInputsStillCurrent(expected: BrowserState, now: BrowserState): boolean {
  if (readPolicyKeyOf(now as never) !== readPolicyKeyOf(expected as never)) return false;
  return ANALYSIS_INPUT_GLOBAL_KEYS.every(key =>
    key === 'datasets'
      ? sameDatasetIntent(now.datasets, expected.datasets)
      : sameAnalysisInputValue(now[key], expected[key]),
  );
}

export function beginProgressiveAnalysis(
  kind: Kind,
  keys: string[],
  options?: { displayedOnly?: boolean; displayedScopeForKey?: (st: BrowserState, key: string) => string[] },
) {
  cancelProgressiveAnalysis();
  const controller = new AbortController();
  let expected = useBrowserStore.getState();
  const views = captureRunViews(expected, keys);
  const trackDisplayedCohort = Boolean(options?.displayedOnly);
  const displayedScopeForKey = options?.displayedScopeForKey;
  let applying = false;
  let refining = false;
  const globals = ANALYSIS_INPUT_GLOBAL_KEYS;
  // One run over all its views: any of them moving stops it (3.0.0 audit MED-1).
  const viewsCurrent = (now: BrowserState) => runViewsStillCurrent(views, now);
  // The run's population (Codex round 3 #19): the read policy (fix/fb-314's one key: Min footprints, Max gap, the
  // quality and signal filters) and each panel's display scope inputs kept outside the browser store (hidden reads,
  // split membership) or keyed by dataset (a notebook read filter). Displayed-only runs also track the full
  // per-dataset display cohort key (caps, backgroundReadCap, pins, CIGAR/SV/gap toggles) and the panel's live
  // alias-aware displayed membership so resizing or changing any display input immediately aborts staging/commit.
  const population = () => {
    const readActions = useReadActionsStore.getState();
    const hidden = readActions.excludedReadIds;
    const pins = readActions.pinnedReadIds;
    const split = useSplitPanelStore.getState().reads;
    const st = useBrowserStore.getState();
    return { policy: readPolicyKeyOf(st as never), inputs: keys.map(key => {
      const ds = st.panels.find(p => (p.stateKey ?? p.datasetId) === key)?.datasetId ?? key;
      // (A notebook filter by content: a resent identical list is the same population; Codex round 4 #22.)
      const notebook = st.jupyterReadFilter?.[ds];
      const displayedMembership = trackDisplayedCohort && displayedScopeForKey
        ? displayedScopeForKey(st, key).join('\u0000')
        : null;
      return [
        hidden[key],
        split[key],
        notebook ? notebook.join('\u0000') : notebook,
        ...(trackDisplayedCohort ? [dynamicFitCohortKey(st, ds, pins), displayedMembership] : []),
      ] as unknown[];
    }) };
  };
  let expectedPopulation = population();
  const populationCurrent = () => {
    const now = population();
    return now.policy === expectedPopulation.policy
      && now.inputs.every((inputs, i) => inputs.every((v, j) => v === expectedPopulation.inputs[i][j]));
  };
  const matches = (now: BrowserState) => viewsCurrent(now)
    && globals.every(key => (key === 'datasets' ? sameDatasetIntent(expected.datasets, now.datasets) : expected[key] === now[key]))
    && expected.activeColormap.qualityFilters === now.activeColormap.qualityFilters
    && keys.every(key => sortStateStillCurrent(expected, now, key))
    && populationCurrent();
  let unsubscribe = () => {};
  const run = {
    signal: controller.signal,
    current: () => !controller.signal.aborted && active === run && matches(useBrowserStore.getState()),
    cancel: (reason?: 'locus' | 'changed') => {
      controller.abort();
      unsubscribe();
      if (active === run) {
        active = null;
        useAnalysisProgress.setState({ activeKind: null, progress: { kind, refining: false, text: stoppedText(kind, refining, reason) } });
      }
    },
    commit: (apply: () => void) => {
      if (!run.current()) return false;
      applying = true;
      try { apply(); } finally { expected = useBrowserStore.getState(); expectedPopulation = population(); applying = false; }
      return true;
    },
    refine: () => {
      refining = true;
      if (run.current()) useAnalysisProgress.setState({ activeKind: kind, progress: { kind,
        text: 'Preview shown · refining the full active subset…', refining: true } });
    },
    complete: () => { if (run.current()) useAnalysisProgress.setState({ activeKind: null, progress: null }); },
    dispose: () => {
      unsubscribe();
      if (active === run) {
        if (useAnalysisProgress.getState().progress?.refining) run.cancel();
        else {
          active = null;
          useAnalysisProgress.setState({ activeKind: null });
        }
      }
    },
  };
  active = run;
  useAnalysisProgress.setState({ activeKind: kind, progress: null });
  // A panel it ran for moved (or the main locus did): said so, the run's results belong to the old locus.
  const onChange = () => {
    const now = useBrowserStore.getState();
    if (!applying && !matches(now)) run.cancel(viewsCurrent(now) ? 'changed' : 'locus');
  };
  const unsubscribers = [useBrowserStore.subscribe(onChange), useReadActionsStore.subscribe(onChange),
    useSplitPanelStore.subscribe(onChange)];
  unsubscribe = () => { for (const off of unsubscribers) off(); };
  return run;
}
