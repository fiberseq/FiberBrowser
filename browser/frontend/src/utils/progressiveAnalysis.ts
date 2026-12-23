import { create } from 'zustand';
import { useBrowserStore, type BrowserState } from '../stores/browserStore';
import { matchesExactId, shownBy } from './panelDisplayScope';
import { captureRunViews, runViewsStillCurrent } from './panelRunScope';
import { readPolicyKeyOf } from './readPolicyKey';
import { dynamicFitCohortKey } from './dynamicClusterCohort';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { setClusterRefiningActive } from './clusterRunner';

type Kind = 'cluster' | 'sort';
export type StopReason =
  | 'locus'
  | 'filters'
  | 'clusters'
  | 'peaks'
  | 'settings'
  | 'datasets'
  | 'order'
  | 'restore'
  | 'changed';

type Progress = { kind: Kind; text: string; refining: boolean; keys?: string[] };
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

interface ActiveRunRecord {
  kind: Kind;
  keys: string[];
  isRefining: () => boolean;
  cancel: (reason?: StopReason) => void;
  settled: Promise<'completed' | 'cancelled'>;
}

let active: ActiveRunRecord | null = null;
export function cancelProgressiveAnalysis() { active?.cancel(); }
/** The preview/refinement run now in progress (identity; null: none). */
export function activeProgressiveRun(): object | null { return active; }

/** Details for a currently running cluster analysis/refinement, or null when idle. */
export function activeClusterRefinement(): {
  refining: boolean;
  keys: string[];
  wait: () => Promise<'completed' | 'cancelled'>;
} | null {
  if (!active || active.kind !== 'cluster') return null;
  const current = active;
  return {
    refining: current.isRefining(),
    keys: [...current.keys],
    wait: () => current.settled,
  };
}

/** Wait for any active cluster analysis/refinement to complete or cancel. */
export async function waitForActiveClusterRefinement(): Promise<'idle' | 'completed' | 'cancelled'> {
  if (!active || active.kind !== 'cluster') return 'idle';
  return active.settled;
}

function reasonPhrase(kind: Kind, reason?: StopReason): string {
  switch (reason) {
    case 'locus':
      return 'the locus changed';
    case 'filters':
      return 'the read filters changed';
    case 'clusters':
      return 'the clusters changed';
    case 'peaks':
      return 'the selected peaks or features changed';
    case 'settings':
      return kind === 'cluster' ? 'the clustering settings changed' : 'the settings changed';
    case 'datasets':
      return 'the datasets changed';
    case 'order':
      return 'the read order changed';
    case 'restore':
      return 'the workspace state was restored';
    case 'changed':
      return 'the clusters, filters, read order or settings changed';
    default:
      return '';
  }
}

/** What the progress line says when a run is stopped (`reason` names the specific input that changed). */
export function stoppedText(kind: Kind, refining: boolean, reason?: StopReason): string {
  const phrase = reasonPhrase(kind, reason);
  if (phrase) {
    const again = reason === 'locus'
      ? (kind === 'cluster' ? 'Cluster again here.' : 'Sort again here.')
      : (kind === 'cluster' ? 'Cluster again.' : 'Sort again.');
    return refining
      ? `Refinement stopped: ${phrase}, so the result shown is the preview. ${again}`
      : `Stopped: ${phrase} before it finished, so nothing was applied. ${again}`;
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

function sameValue(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (a == null || b == null) return a === b;
  if (typeof a !== typeof b) return false;
  if (a instanceof Set && b instanceof Set) {
    if (a.size !== b.size) return false;
    for (const v of a) if (!b.has(v)) return false;
    return true;
  }
  if (typeof a === 'object') {
    try {
      return JSON.stringify(a) === JSON.stringify(b);
    } catch {
      return false;
    }
  }
  return false;
}

function sameOptionalSet<T>(a: Set<T> | null | undefined, b: Set<T> | null | undefined): boolean {
  const aSize = a?.size ?? 0;
  const bSize = b?.size ?? 0;
  if (aSize !== bSize) return false;
  if (aSize === 0) return true;
  for (const v of a!) if (!b!.has(v)) return false;
  return true;
}

/** Strict filter-set comparison: an absent filter (undefined/null) is distinct from an explicit empty Set (0 reads). */
function sameFilterSet<T>(a: Set<T> | null | undefined, b: Set<T> | null | undefined): boolean {
  const aHas = a != null;
  const bHas = b != null;
  if (aHas !== bHas) return false;
  if (!aHas) return true;
  if (a!.size !== b!.size) return false;
  for (const v of a!) if (!b!.has(v)) return false;
  return true;
}

/** Compare cluster tree structure & assignments while optionally ignoring pure UI focus edits on nodes. */
function sameClusterTreeNodes(
  a: BrowserState['clusterTreeNodes'],
  b: BrowserState['clusterTreeNodes'],
  checkFocus: boolean,
): boolean {
  if (a === b) return true;
  const aKeys = Object.keys(a);
  const bKeys = Object.keys(b);
  // Only tolerate object replacement when comparing non-empty nodes differing purely in UI focus.
  if (aKeys.length === 0 || aKeys.length !== bKeys.length) return false;
  for (const id of aKeys) {
    const na = a[id];
    const nb = b[id];
    if (na === nb) continue;
    if (!na || !nb) return false;
    if (
      na.parentId !== nb.parentId
      || na.assignments !== nb.assignments
      || !sameValue(na.readScope, nb.readScope)
      || !sameValue(na.labelSpaces, nb.labelSpaces)
    ) {
      return false;
    }
    if (checkFocus && !sameValue(na.focus, nb.focus)) {
      return false;
    }
  }
  return true;
}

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
      if (!sameValue((x as unknown as Record<string, unknown>)[k], (y as unknown as Record<string, unknown>)[k])) return false;
    }
    return true;
  });
}

/** One preview/refinement owns its original scope until real user inputs change.
 * Display refetches and benign navigation (pan/zoom inside the loaded window) are allowed.
 * Locus jumps, filters, cluster/setting/peak/dataset changes, restore, or a newer operation
 * abort network work and report specifically what changed.
 */
/** A sort warm-up's stand-in for a run (3.1.5, features/clusterRefill/sortWarm.ts): it takes no turn (a user's
 * analysis is never stopped by it), shows no progress and commits nothing; only its signal stops it. */
export function warmRun(signal: AbortSignal) {
  return {
    signal,
    current: () => !signal.aborted,
    cancel: (_reason?: StopReason) => {},
    commit: (_apply: () => void) => false,
    commitReconciled: (_apply: () => void) => {},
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
export function analysisInputsStillCurrent(
  expected: BrowserState,
  now: BrowserState,
  opts?: { checkTreeFocus?: boolean },
): boolean {
  if (readPolicyKeyOf(now as never) !== readPolicyKeyOf(expected as never)) return false;
  const checkFocus = Boolean(opts?.checkTreeFocus);
  return ANALYSIS_INPUT_GLOBAL_KEYS.every(key =>
    key === 'datasets'
      ? sameDatasetIntent(now.datasets, expected.datasets)
      : key === 'clusterTreeNodes'
        ? (
          (Object.keys(now.clusterTreeNodes ?? {}).length === 0 && Object.keys(expected.clusterTreeNodes ?? {}).length === 0)
          || sameClusterTreeNodes(now.clusterTreeNodes, expected.clusterTreeNodes, checkFocus)
        )
        : sameAnalysisInputValue(now[key], expected[key]),
  );
}

export interface ProgressiveAnalysisOptions {
  /** True when clustering a selected/focused cluster subset (so clusterFocus/selectedClusters are inputs). */
  subcluster?: boolean;
  displayedOnly?: boolean;
  displayedScopeForKey?: (st: BrowserState, key: string) => string[];
}

export function beginProgressiveAnalysis(kind: Kind, keys: string[], opts?: ProgressiveAnalysisOptions) {
  cancelProgressiveAnalysis();
  const controller = new AbortController();
  let expected = useBrowserStore.getState();
  const views = captureRunViews(expected, keys);
  const subcluster = Boolean(opts?.subcluster);
  const trackDisplayedCohort = Boolean(opts?.displayedOnly);
  const displayedScopeForKey = opts?.displayedScopeForKey;
  let applying = false;
  let refining = false;
  let resolveSettled!: (outcome: 'completed' | 'cancelled') => void;
  let settledDone = false;
  const settled = new Promise<'completed' | 'cancelled'>(resolve => { resolveSettled = resolve; });
  const finishSettled = (outcome: 'completed' | 'cancelled') => {
    if (settledDone) return;
    settledDone = true;
    resolveSettled(outcome);
  };

  // Benign navigation (pan/zoom inside the loaded/prefetched window) does NOT cancel a running refinement;
  // displayed-only fits require exact views, while full refinement survives benign pans within the loaded window.
  const viewsCurrent = (now: BrowserState) =>
    trackDisplayedCohort ? runViewsStillCurrent(views, now) : runViewsStillCurrent(views, now, 'loadedWindow');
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
      const hid = hidden[key];
      const hidKey = hid && hid.size > 0 ? [...hid].sort().join('\u0000') : '';
      const displayedMembership = trackDisplayedCohort && displayedScopeForKey
        ? displayedScopeForKey(st, key).join('\u0000')
        : null;
      return [
        hidKey,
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

  const clusterSettingsFields: Array<keyof BrowserState> = [
    'clusterK', 'clusterMethod', 'clusterResolution', 'clusterFeatureRules',
    'subnucleosomalThreshold', 'accessibilityThreshold', 'analysisSampleCount',
    'analysisSampleSeed', 'clusterPreparationCount',
  ];
  const peakFields: Array<keyof BrowserState> = [
    'selectedPeaks', 'peakModes', 'peaksByRule', 'selectedGenes', 'selectedFeatures', 'clusterPeakMode',
  ];

  /** Return the specific StopReason why the run is no longer valid, or null when still current. */
  const invalidReason = (now: BrowserState): StopReason | null => {
    if (!viewsCurrent(now)) return 'locus';
    if (expected._lastRestoreTime !== now._lastRestoreTime) return 'restore';
    if (!sameDatasetIntent(expected.datasets, now.datasets) || !sameOptionalSet(expected.selectedDatasets, now.selectedDatasets)) {
      return 'datasets';
    }
    if (expected.spanningOnly !== now.spanningOnly
      || expected.minFootprints !== now.minFootprints
      || !sameValue(expected.signalFilters, now.signalFilters)
      || !sameValue(expected.activeColormap.qualityFilters, now.activeColormap.qualityFilters)
      || !populationCurrent()) {
      return 'filters';
    }
    for (const key of keys) {
      if (!sameFilterSet(expected.filteredReadIds[key], now.filteredReadIds[key])) return 'filters';
      const panelChanged = expected.panels.filter(p => (p.stateKey ?? p.datasetId) === key).some(p => {
        const cur = now.panels.find(n => n.id === p.id);
        return !cur || cur.readSubset !== p.readSubset || cur.strand !== p.strand || cur.collapsed !== p.collapsed;
      });
      if (panelChanged) return 'filters';
    }
    const checkFocus = kind === 'sort' || subcluster;
    if (expected.activeClusterTreeNodeId !== now.activeClusterTreeNodeId
      || !sameClusterTreeNodes(expected.clusterTreeNodes, now.clusterTreeNodes, checkFocus)
      || expected.clusterGroupLabels !== now.clusterGroupLabels) {
      return 'clusters';
    }
    for (const key of keys) {
      if (expected.clusterAssignments[key] !== now.clusterAssignments[key]) return 'clusters';
      if (kind === 'sort' || subcluster) {
        if (!sameOptionalSet(expected.selectedClusters[key], now.selectedClusters[key])) return 'clusters';
        if (!sameOptionalSet(expected.clusterFocus[key], now.clusterFocus[key])) return 'clusters';
      }
    }
    if (kind === 'sort') {
      for (const key of keys) {
        if (expected.clusterOrder[key] !== now.clusterOrder[key]) return 'order';
        if (expected.readSortOrder[key] !== now.readSortOrder[key]) return 'order';
        if (expected.jupyterReadOrder[key] !== now.jupyterReadOrder[key]) return 'order';
      }
    }
    if (peakFields.some(f => !sameValue(expected[f], now[f]))) return 'peaks';
    if (clusterSettingsFields.some(f => !sameValue(expected[f], now[f]))) return 'settings';
    return null;
  };

  let unsubscribe = () => {};
  const record: ActiveRunRecord = {
    kind,
    keys: [...keys],
    isRefining: () => refining,
    cancel: (reason?: StopReason) => {
      controller.abort();
      unsubscribe();
      if (active === record) {
        active = null;
        if (kind === 'cluster') setClusterRefiningActive(false);
        useAnalysisProgress.setState({ activeKind: null, progress: { kind, refining: false, text: stoppedText(kind, refining, reason), keys: [...keys] } });
      }
      finishSettled('cancelled');
    },
    settled,
  };

  const run = {
    signal: controller.signal,
    current: () => !controller.signal.aborted && active === record && invalidReason(useBrowserStore.getState()) === null,
    cancel: (reason?: StopReason) => record.cancel(reason),
    commit: (apply: () => void) => {
      if (!run.current()) return false;
      applying = true;
      try { apply(); } finally { expected = useBrowserStore.getState(); expectedPopulation = population(); applying = false; }
      return true;
    },
    commitReconciled: (apply: () => void) => {
      applying = true;
      try { apply(); } finally { expected = useBrowserStore.getState(); expectedPopulation = population(); applying = false; }
      unsubscribe();
      if (active === record) {
        active = null;
        if (kind === 'cluster') setClusterRefiningActive(false);
        useAnalysisProgress.setState({ activeKind: null, progress: null });
      }
      finishSettled('completed');
    },
    refine: () => {
      refining = true;
      if (run.current()) {
        useAnalysisProgress.setState({
          activeKind: kind,
          progress: { kind, text: 'Preview shown · refining the full active subset…', refining: true, keys: [...keys] },
        });
      }
    },
    complete: () => {
      if (run.current()) {
        if (kind === 'cluster') setClusterRefiningActive(false);
        useAnalysisProgress.setState({ activeKind: null, progress: null });
        finishSettled('completed');
      }
    },
    dispose: () => {
      unsubscribe();
      if (active === record) {
        if (useAnalysisProgress.getState().progress?.refining) record.cancel();
        else {
          active = null;
          if (kind === 'cluster') setClusterRefiningActive(false);
          useAnalysisProgress.setState({ activeKind: null });
          finishSettled('completed');
        }
      } else {
        finishSettled(controller.signal.aborted ? 'cancelled' : 'completed');
      }
    },
  };
  active = record;
  if (kind === 'cluster') setClusterRefiningActive(true);
  useAnalysisProgress.setState({ activeKind: kind, progress: null });
  const onChange = () => {
    if (applying) return;
    const reason = invalidReason(useBrowserStore.getState());
    if (reason !== null) record.cancel(reason);
  };
  const unsubscribers = [useBrowserStore.subscribe(onChange), useReadActionsStore.subscribe(onChange),
    useSplitPanelStore.subscribe(onChange)];
  unsubscribe = () => { for (const off of unsubscribers) off(); };
  return run;
}
