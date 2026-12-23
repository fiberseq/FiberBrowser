/**
 * What the class selection does (right-click menu, selection bar, the hub's Combinations tab): a front end on the
 * engine the toolbar and the feature hub already use — `selectedFeatures`, `/api/features/states`,
 * `patternGroups` / `applyReadGroups` (Cluster), `filterBySelectedFeatures` (Filter), `sortBySelectedFeatures` (Sort)
 * and the hub selection. Every selection change and every applied filter or grouping is an undo step.
 */
import { getFeatureStates } from '../../api/features';
import { getTargetDatasetIds, useBrowserStore } from '../../stores/browserStore';
import { featureKey, type FeatureRef } from '../../stores/featureStore';
import { seedHistoryBaseline } from '../../stores/historySlice';
import {
  clusterSelectedFeatures, featuresInView, filterBySelectedFeatures, patternGroups, requestGuard, sortBySelectedFeatures,
  shownFeatureStates, STALE, statesOfShownReads, toolbarStateKeyMap } from '../../utils/featureClustering';
import { applyReadGroups } from '../../utils/readGroups';
import { hubProviders } from '../hub/hubState';
import type { FeatureSet } from '../hub/types';
import {
  classColumns, foldStates, hubEntryFor, kCapMessage, passes, selectionText, type ClassColumn, type FilterMode,
} from './model';

// ---------------------------------------------------------------- the selection
const keysOf = (refs: FeatureRef[]) => new Set(refs.map(featureKey));

/** Change the selection as one undo step ("Select classes: G1 · FP3"). */
function commit(next: FeatureRef[], label: string): void {
  const s = useBrowserStore.getState();
  const before = s.selectedFeatures.map(featureKey).join('\n');
  if (next.map(featureKey).join('\n') === before) return;
  seedHistoryBaseline(s, 'Before selecting classes', 'other');
  s.setSelectedFeatures(next);
  const now = classColumns(useBrowserStore.getState().selectedFeatures);
  useBrowserStore.getState().pushSnapshot(`${label}${now.length ? ` (${selectionText(now)})` : ''}`, { kind: 'other' });
}

/** Add a class's refs (all of them: a footprint family in each of its datasets). */
export function addClasses(refs: FeatureRef[]): void {
  const s = useBrowserStore.getState();
  const have = keysOf(s.selectedFeatures);
  const extra = refs.filter(r => !have.has(featureKey(r)));
  if (extra.length) commit([...s.selectedFeatures, ...extra], 'Select classes');
}

export function removeClasses(refs: FeatureRef[]): void {
  const s = useBrowserStore.getState();
  const drop = keysOf(refs);
  commit(s.selectedFeatures.filter(r => !drop.has(featureKey(r))), 'Deselect classes');
}

/** Shift / cmd-click: in when any of its refs is out, else out. */
export function toggleClasses(refs: FeatureRef[]): void {
  const have = keysOf(useBrowserStore.getState().selectedFeatures);
  if (refs.every(r => have.has(featureKey(r)))) removeClasses(refs); else addClasses(refs);
}

export function onlyClasses(refs: FeatureRef[]): void {
  commit([...new Map(refs.map(r => [featureKey(r), r])).values()], 'Select classes');
}

export function clearClasses(): void {
  commit([], 'Clear the class selection');
}

export function isSelected(refs: FeatureRef[], selected: FeatureRef[]): boolean {
  const have = keysOf(selected);
  return refs.length > 0 && refs.every(r => have.has(featureKey(r)));
}

/** The selection on the main view's chromosome as classes (a class elsewhere stays selected, shown as not available). */
export function selectedColumns(): { refs: FeatureRef[]; columns: ClassColumn[]; elsewhere: ClassColumn[] } {
  const { features } = featuresInView();
  const all = useBrowserStore.getState().selectedFeatures;
  const here = keysOf(features);
  return { refs: features, columns: classColumns(features), elsewhere: classColumns(all.filter(r => !here.has(featureKey(r)))) };
}

// ---------------------------------------------------------------- actions on the reads
const none = () => 'Select classes first: right-click a class in the tracks above the reads, or shift-click it.';

/** Filter the target panels' reads: with all, any or none of the selected classes (the toolbar's filter engine). */
export async function filterClasses(mode: FilterMode): Promise<string | null> {
  const { refs, columns } = selectedColumns();
  if (!refs.length) return none();
  const label = `Classes > ${mode === 'all' ? 'with all of' : mode === 'any' ? 'with any of' : 'with none of'} ${selectionText(columns)}`;
  return filterBySelectedFeatures(mode, { features: refs, label, target: 'analysis-filter' });
}

/** Keep the reads in exactly one combination ('1' present, '0' absent per class; reads not callable are not kept). */
export async function filterExactCombination(key: string, comboName: string): Promise<string | null> {
  const { refs, columns } = selectedColumns();
  if (!refs.length) return none();
  const keyMap = toolbarStateKeyMap();
  const s0 = useBrowserStore.getState();
  const targets = getTargetDatasetIds(s0.selectedDatasets, s0.panels, s0.datasets);
  const current = requestGuard('filter');
  try {
    const folded = foldStates(await shownFeatureStates(getFeatureStates(refs)), refs, columns);
    if (!current()) return STALE;
    const writes: [string, Set<string>][] = [];
    for (const ds of targets) {
      const reads = folded.by_dataset[ds];
      if (!reads) continue;
      const applies = folded.features.map(f => !f.datasets.length || f.datasets.includes(ds));
      // The combination means the same here only where every class of it applies.
      const want = [...key].map((c, i) => (applies[i] ? c : '.')).join('');
      if (want !== key) continue;
      const keep = new Set(Object.entries(reads).filter(([, st]) => passes(st, applies, { exact: key }) === true).map(([n]) => n));
      for (const k of keyMap[ds] ?? [ds]) writes.push([k, keep]);
    }
    if (!writes.length) return `No target panel's dataset has every class of ${comboName}.`;
    if (writes.every(([, keep]) => keep.size === 0)) return `No read of the target panels is in ${comboName}.`;
    const label = `Classes > exactly ${comboName}`;
    seedHistoryBaseline(useBrowserStore.getState(), 'Before read filter', 'filtering');
    for (const [k, keep] of writes) useBrowserStore.getState().setFilteredReadIds(k, keep, { target: 'analysis-filter', label });
    useBrowserStore.getState().pushSnapshot(`Filter: ${label}`);
    return null;
  } catch (e) {
    return String((e as Error).message ?? e);
  }
}

export interface ClusterOutcome { error: string | null; groups?: Array<{ label: string; count: number }> }

/**
 * One read group per present/absent combination of the selected classes (the toolbar's pattern engine), largest first,
 * empty combinations absent; reads not callable for a class: "Not covered" (or left out of the groups).
 */
export async function clusterClasses(): Promise<ClusterOutcome> {
  const { refs, columns } = selectedColumns();
  if (!refs.length) return { error: none() };
  const p = useBrowserStore.getState().classSelectParams;
  const cap = kCapMessage(columns.length, p.maxK);
  if (cap) return { error: cap };
  if (p.clusterEngine === 'planners') return { error: await clusterSelectedFeatures() };
  const keyMap = toolbarStateKeyMap();
  const current = requestGuard('cluster');
  try {
    const fetched = await shownFeatureStates(getFeatureStates(refs));
    if (!current()) return { error: STALE };
    // Only the reads the target panels show number the combinations, as the toolbar's Cluster (merge audit 63 Codex
    // 32 r3 #14): a filtered-out population never takes a group or a count.
    const folded = foldStates(statesOfShownReads(fetched, keyMap), refs, columns);
    const reps = columns.map(c => c.refs[0]);
    const input = patternGroups(folded, reps, { notCovered: p.notCovered, naLabel: 'Not covered', shortNames: columns.map(c => c.short) });
    if (!input.groups.some(g => g.key !== 'na')) return { error: `No read is callable for all of ${selectionText(columns)}.` };
    applyReadGroups(input, keyMap, `Cluster into combinations of ${selectionText(columns)}`);
    return { error: null, groups: input.groups.map(g => ({ label: g.label, count: g.count })) };
  } catch (e) {
    return { error: String((e as Error).message ?? e) };
  }
}

/** Sort the target panels' reads by combination (members of more classes first, then by pattern). */
export async function sortClasses(): Promise<string | null> {
  if (!selectedColumns().refs.length) return none();
  return sortBySelectedFeatures();
}

// ---------------------------------------------------------------- the feature hub
/** The browser providers' sets for the main view (what the hub lists). */
export function providerSetsNow(): FeatureSet[] {
  const s = useBrowserStore.getState();
  const view = { chrom: s.chrom, start: s.start, end: s.end };
  return hubProviders().flatMap(p => { try { return p.sets(s, view); } catch { return []; } });
}

/**
 * Show the selected classes in the hub (one selection, HUB_32 P2: they are already the hub's selection). The provider
 * hits holding them refresh their hub entries (scores, values, provenance); returns a notice naming any class no hub
 * set lists in this view.
 */
export function sendClassesToHub(open = true): string {
  const { columns } = selectedColumns();
  if (!columns.length) return none();
  const sets = providerSetsNow();
  const entries = columns.map(c => hubEntryFor(c, sets));
  const found = entries.filter((e): e is NonNullable<typeof e> => Boolean(e));
  const store = useBrowserStore.getState();
  if (found.length) {
    store.setFeatureHub(hub => {
      const byKey = new Map(found.map(h => [`${h.setId}|${h.hitId}`, h]));
      const kept = hub.selected.map(h => byKey.get(`${h.setId}|${h.hitId}`) ?? h);
      const have = new Set(kept.map(h => `${h.setId}|${h.hitId}`));
      return { selected: [...kept, ...found.filter(h => !have.has(`${h.setId}|${h.hitId}`))] };
    });
  }
  if (open) store.openAnalysisPanel('feature-hub');
  const missing = columns.filter((_, i) => !entries[i]).map(c => c.short);
  return missing.length ? `In the hub selection: ${found.length}; not listed in the hub for this view: ${missing.join(', ')}.` : `In the hub selection: ${found.length}.`;
}

/** Open the hub's Combinations tab (the quantification of the selection). */
export function quantifyInHub(): void {
  const store = useBrowserStore.getState();
  store.setFeatureHub(hub => ({ ui: { ...hub.ui, tab: 'combos' } }));
  store.openAnalysisPanel('feature-hub');
}

// ---------------------------------------------------------------- one entry point for menus and the bar
export async function runClassAction(action: string, clicked?: FeatureRef[]): Promise<string | null> {
  const p = useBrowserStore.getState().classSelectParams;
  switch (action) {
    case 'cs:add': if (clicked) addClasses(clicked); return null;
    case 'cs:remove': if (clicked) removeClasses(clicked); return null;
    case 'cs:only': if (clicked) onlyClasses(clicked); return null;
    case 'cs:filter': return filterClasses(p.defaultFilter);
    case 'cs:filter-all': return filterClasses('all');
    case 'cs:filter-any': return filterClasses('any');
    case 'cs:filter-none': return filterClasses('none');
    case 'cs:cluster': return (await clusterClasses()).error;
    case 'cs:sort': return sortClasses();
    case 'cs:hub': { const note = sendClassesToHub(); return note.includes('not listed') ? note : null; }
    case 'cs:quantify': quantifyInHub(); return null;
    case 'cs:clear': clearClasses(); return null;
    default: return null;
  }
}

/** Run an action and show what went wrong (or a notice) in the app's message line, never a native dialog. */
export function runAndReport(action: string, clicked?: FeatureRef[]): void {
  void runClassAction(action, clicked).then(msg => { if (msg) useBrowserStore.getState().setError(msg); });
}
