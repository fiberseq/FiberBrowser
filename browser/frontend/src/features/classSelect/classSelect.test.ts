import '../../lab/testSetup';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { FeatureStates } from '../../api/features';

const api = vi.hoisted(() => ({ states: null as unknown, calls: [] as unknown[] }));
vi.mock('../../api/features', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/features')>()),
  getFeatureStates: vi.fn(async (features: unknown) => { api.calls.push(features); return api.states; }),
}));

import { useBrowserStore } from '../../stores/browserStore';
import { featureKey, type FeatureRef } from '../../stores/featureStore';
import { useTrackMenuStore } from '../../stores/trackMenuStore';
import { patternGroups } from '../../utils/featureClustering';
import { registerHubProvider, type HubSelected } from '../hub/hubState';
import {
  availability, classColumns, classKey, classMenuEntries, classShortName, comboLabel, comboStats, densityMatchedShare, foldStates,
  hubEntryFor, kCapMessage, normalizeParams, pairRuns, passes, quantileEdges, selectionSpan, wantsDensityMatch, CLASS_SELECT_DEFAULTS,
} from './model';
import {
  addClasses, clearClasses, clusterClasses, filterClasses, filterExactCombination, onlyClasses, removeClasses, runClassAction,
  sendClassesToHub, toggleClasses,
} from './actions';
import { openClassMenu, toggleOnModifier } from './menu';
import { pairMatrix, pairRequests, pairRunLabel, pairViewKey } from './pairwise';
import { assocHiddenKey } from '../hub/assocHidden';
import type { AssocRun } from '../hub/hubState';
import type { FeatureSet } from '../hub/types';

// ---------------------------------------------------------------- synthetic classes (public-safe)
const fp = (ds: string, family = 'fam3', label = 'Class 3'): FeatureRef =>
  ({ kind: 'fp-class', source: 'job-fp', id: family, datasetId: ds, chrom: 'chrS', start: 2000, end: 2040, label, colour: '#aa0000' });
const nfr = (id = 'N2:V1'): FeatureRef =>
  ({ kind: 'nfr-variant', source: 'job-nfr', id, chrom: 'chrS', start: 1500, end: 1800, label: id.replace(':', ' '), colour: '#00aa00' });
const geoHit = (id = 'geometry:G1'): HubSelected => ({ setId: 'browser:nuc-geometries:p9', hitId: id, typeId: 'nuc.geometry', chrom: 'chrS',
  start: 3000, end: 4500, anchor: 3750, label: 'G1', datasets: ['dsA', 'dsB'], hasStates: true, stateSpec: { kind: 'nuc-geometry', geometryId: 'g1' } });
const geo = (): FeatureRef => ({ kind: 'nuc-geometry' as FeatureRef['kind'], source: 'browser:nuc-geometries:p9', id: 'geometry:G1', chrom: 'chrS',
  start: 3000, end: 4500, label: 'G1', colour: '#0000aa', hubHit: geoHit() });

/** states: features in request order; reads per dataset. */
function statesOf(refs: FeatureRef[], byDataset: Record<string, Record<string, string>>, datasets: Record<number, string[]>): FeatureStates {
  return {
    features: refs.map((r, i) => {
      const members: Record<string, number> = {}, evaluated: Record<string, number> = {};
      for (const [ds, reads] of Object.entries(byDataset)) for (const s of Object.values(reads)) {
        if (s[i] !== '.') evaluated[ds] = (evaluated[ds] ?? 0) + 1;
        if (s[i] === '1') members[ds] = (members[ds] ?? 0) + 1;
      }
      return { kind: r.kind, source: r.source, id: r.id, dataset_id: r.datasetId ?? null, datasets: datasets[i] ?? [], label: r.label ?? r.id,
        span: [r.start!, r.end!] as [number, number], members, evaluated };
    }),
    by_dataset: byDataset,
  };
}

// three classes from three panels, two datasets; the FP family is found in both (one class, two refs)
const REFS = [geo(), fp('dsA'), fp('dsB'), nfr()];
const BY_DS = {
  //       G1 FP(A) FP(B) NFR
  dsA: { a1: '11.1', a2: '11.1', a3: '10.0', a4: '01.1', a5: '1..1', a6: '00.0', a7: '11.0' },
  dsB: { b1: '1.11', b2: '1.01', b3: '0.00', b4: '..11', b5: '1.11' },
};
const DSETS = { 0: ['dsA', 'dsB'], 1: ['dsA'], 2: ['dsB'], 3: ['dsA', 'dsB'] };

function resetStore() {
  api.calls = [];
  useBrowserStore.setState({
    datasets: [{ id: 'dsA', label: 'A', available_layers: {} }, { id: 'dsB', label: 'B', available_layers: {} }],
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'dsA', subTracks: [] }, { id: 'pB', contentType: 'dataset', datasetId: 'dsB', subTracks: [] }],
    selectedDatasets: new Set(), chrom: 'chrS', start: 1000, end: 6000,
    clusterAssignments: {}, clusterOrder: {}, clusterFocus: {}, clusterPatterns: {}, clusterPeakRegions: [], clusterCentroids: {},
    clusterPeakWidths: [], dynamicClustering: false, svSplits: {}, clusterGroupLabels: {}, clusterTreeNodes: {}, activeClusterTreeNodeId: null,
    readSortOrder: {}, jupyterReadOrder: {}, selectedClusters: {}, filteredReadIds: {}, readFilterSources: {}, activeReadIds: {},
    selectedFeatures: [], _historyStack: [], _historyPointer: -1, classSelectParams: CLASS_SELECT_DEFAULTS,
  } as never);
  useTrackMenuStore.setState({ menu: null });
}

describe('classes (columns) and names', () => {
  it('one footprint family in two datasets is one class; NFR variants and geometries are their own', () => {
    const cols = classColumns(REFS);
    expect(cols.map(c => c.short)).toEqual(['G1', 'FP3', 'NFR2 V1'.replace('NFR2', 'N2')]);
    expect(cols[1].refs.map(r => r.datasetId)).toEqual(['dsA', 'dsB']);
    expect(classKey(fp('dsA'))).toBe(classKey(fp('dsB')));
    expect(classShortName(fp('dsA', 'f', '#12'))).toBe('FP12');
  });
  it('two classes with one short name stay distinct', () => {
    const other = { ...fp('dsA'), source: 'job-other' };
    expect(classColumns([fp('dsA'), other]).map(c => c.short)).toEqual(['FP3', 'FP3′']);
  });
  it('names combinations "G1+ FP3− NFR2+", leaving out classes that do not apply', () => {
    expect(comboLabel('101', ['G1', 'FP3', 'NFR2'])).toBe('G1+ FP3− NFR2+');
    expect(comboLabel('1.0', ['G1', 'FP3', 'NFR2'])).toBe('G1+ NFR2−');
  });
});

describe('folding states into classes', () => {
  const states = statesOf(REFS, BY_DS, DSETS);
  const cols = classColumns(REFS);
  const folded = foldStates(states, REFS, cols);
  it('takes each read\'s own dataset\'s ref for a per-dataset class', () => {
    expect(folded.by_dataset.dsA).toMatchObject({ a1: '111', a3: '100', a5: '1.1' });
    expect(folded.by_dataset.dsB).toMatchObject({ b1: '111', b2: '101', b4: '.11' });
    expect(folded.features[1].datasets.sort()).toEqual(['dsA', 'dsB']);
    expect(folded.features[1].members).toEqual({ dsA: 4, dsB: 3 });
  });
  it('marks a class with no ref in a dataset as not available there', () => {
    const only = [geo(), fp('dsA'), nfr()];
    const f = foldStates(statesOf(only, { dsA: { x: '111' }, dsB: { y: '1.1' } }, { 0: ['dsA', 'dsB'], 1: ['dsA'], 2: ['dsA', 'dsB'] }), only, classColumns(only));
    expect(availability(f, ['dsA', 'dsB'])).toEqual({ dsA: [true, true, true], dsB: [true, false, true] });
  });
});

describe('combinatorial groups (the toolbar engine, with the class-select options)', () => {
  const cols = classColumns(REFS);
  const folded = foldStates(statesOf(REFS, BY_DS, DSETS), REFS, cols);
  const reps = cols.map(c => c.refs[0]);
  const shortNames = cols.map(c => c.short);
  it('one group per combination, largest first, empty ones absent, not-covered reads apart', () => {
    const g = patternGroups(folded, reps, { naLabel: 'Not covered', shortNames });
    const sizes = g.groups.filter(x => x.key !== 'na').map(x => x.count);
    expect(sizes).toEqual([...sizes].sort((a, b) => b - a));
    expect(g.groups.every(x => x.count > 0)).toBe(true);
    const top = g.groups[0];
    expect(top.key).toBe('111');
    expect(top.label).toBe('G1+ FP3+ N2 V1+');
    expect(top.count).toBe(4);   // a1 a2 b1 b5
    const na = g.groups.find(x => x.key === 'na')!;
    expect(na.label).toBe('Not covered');
    expect(na.count).toBe(2);    // a5 b4: never counted as absent
    expect(g.byDataset.dsA.a5).toBe(na.id);
    expect(g.groups.length).toBeLessThanOrEqual(2 ** 3 + 1);
  });
  it('can leave the not-covered reads out of the groups instead', () => {
    const g = patternGroups(folded, reps, { notCovered: 'exclude', shortNames });
    expect(g.groups.some(x => x.key === 'na')).toBe(false);
    expect(g.byDataset.dsA.a5).toBeUndefined();
    expect(g.byDataset.dsB.b4).toBeUndefined();
  });
  it('the k cap says why', () => {
    expect(kCapMessage(6, 6)).toBeNull();
    expect(kCapMessage(7, 6)).toMatch(/up to 6 .*2\^k = 128 groups/);
  });
});

describe('not covered: the hub and Cluster agree', () => {
  it('a read with no state for any class is in Cluster\'s Not covered group and in the hub\'s not-covered count', () => {
    const byDs = { dsA: { ...BY_DS.dsA, a8: '....' }, dsB: { ...BY_DS.dsB, b6: '....', b7: '....' } };
    const cols = classColumns(REFS);
    const folded = foldStates(statesOf(REFS, byDs, DSETS), REFS, cols);
    const g = patternGroups(folded, cols.map(c => c.refs[0]), { naLabel: 'Not covered', shortNames: cols.map(c => c.short) });
    const st = comboStats(folded, cols.map(c => c.short), ['dsA', 'dsB']);
    expect(st.byDataset.dsA).toMatchObject({ reads: 7, callable: 6, notCovered: 2, uncalled: 1 });
    expect(st.byDataset.dsB).toMatchObject({ reads: 5, callable: 4, notCovered: 3, uncalled: 2 });
    expect(g.groups.find(x => x.key === 'na')!.count).toBe(st.byDataset.dsA.notCovered + st.byDataset.dsB.notCovered);
    // the shares stay over the callable reads
    expect(st.rows.find(r => r.key === '111')!.perDataset.dsA).toEqual({ count: 2, fraction: 2 / 6 });
  });
});

describe('read predicates', () => {
  it('all / any / none / exactly, with not-callable reads never passing', () => {
    const on = [true, true, true];
    expect(passes('111', on, 'all')).toBe(true);
    expect(passes('110', on, 'all')).toBe(false);
    expect(passes('11.', on, 'all')).toBeNull();
    expect(passes('0.1', on, 'any')).toBe(true);
    expect(passes('00.', on, 'any')).toBeNull();
    expect(passes('000', on, 'none')).toBe(true);
    expect(passes('100', on, 'none')).toBe(false);
    expect(passes('101', on, { exact: '101' })).toBe(true);
    expect(passes('1.1', on, { exact: '101' })).toBeNull();
    expect(passes('1.1', [true, false, true], 'all')).toBe(true);
  });
});

describe('quantification', () => {
  const cols = classColumns(REFS);
  const folded = foldStates(statesOf(REFS, BY_DS, DSETS), REFS, cols);
  it('counts and shares over reads callable for every class; prevalence per class', () => {
    const st = comboStats(folded, cols.map(c => c.short), ['dsA', 'dsB']);
    expect(st.byDataset.dsA).toMatchObject({ reads: 7, callable: 6, notCovered: 1, uncalled: 0 });
    expect(st.byDataset.dsB).toMatchObject({ reads: 5, callable: 4, notCovered: 1, uncalled: 0 });
    const all = st.rows.find(r => r.key === '111')!;
    expect(all.perDataset.dsA).toEqual({ count: 2, fraction: 2 / 6 });
    expect(all.perDataset.dsB).toEqual({ count: 2, fraction: 2 / 4 });
    expect(st.rows.reduce((n, r) => n + r.perDataset.dsA.count, 0)).toBe(6);
    expect(st.byDataset.dsA.prevalence[0]).toMatchObject({ members: 5, evaluated: 7 });
    expect(st.matched).toBe(false);
  });
  it('the pattern engine and the quantification agree read for read', () => {
    const g = patternGroups(folded, cols.map(c => c.refs[0]), { shortNames: cols.map(c => c.short) });
    const st = comboStats(folded, cols.map(c => c.short), ['dsA', 'dsB']);
    for (const grp of g.groups.filter(x => x.key !== 'na')) expect(st.rows.find(r => r.key === grp.key)!.total).toBe(grp.count);
  });
  it('numpy-compatible pooled quantile edges', () => {
    expect(quantileEdges([1.0, 2.5, 3.0, 7.2, 8.0, 9.1, 10.0, 12.5, 13.0, 20.0, 4.4], 5).map(v => +v.toFixed(6))).toEqual([3.0, 7.2, 9.1, 12.5]);
  });
  it('density-matched shares follow FiberHMM\'s density_matched_shares on the same data', () => {
    // generated with fiberhmm.nuc.geometries.density_matched_shares (5 bins, at least 5 per bin): A 0.70274, B 0.42434
    const A = [[2.38, 1], [3.7, 1], [6.26, 1], [0.13, 0], [2.59, 1], [9.96, 1], [8.36, 1], [6.39, 1], [6.35, 0], [5.23, 1], [6.71, 1], [7.58, 1], [3.01, 1], [8.66, 1], [7.19, 0], [7.14, 0], [3.95, 0], [4.45, 0], [8.79, 1], [1.36, 1], [9.65, 1], [6.27, 1], [5.07, 1], [3.51, 1], [5.84, 0], [6.82, 0], [8.56, 0], [6.71, 1], [8.61, 0], [9.05, 1], [7.14, 1], [8.32, 1], [2.85, 1], [8.54, 0], [0.89, 0], [4.1, 1], [2.94, 0], [8.73, 1], [6.15, 1], [7.18, 1]];
    const B = [[12.81, 0], [9.05, 0], [7.1, 1], [10.0, 1], [5.97, 0], [10.1, 1], [4.42, 0], [7.14, 0], [12.97, 1], [8.6, 0], [10.44, 0], [9.59, 0], [13.41, 0], [8.31, 0], [6.38, 1], [13.78, 0], [9.48, 1], [8.15, 0], [4.2, 0], [10.32, 1], [10.27, 0], [10.79, 1], [11.07, 0], [4.22, 1], [10.76, 0], [6.51, 0], [9.93, 1], [7.64, 1], [7.69, 0], [7.0, 1], [11.72, 1], [9.69, 0], [7.1, 1], [12.04, 1], [5.87, 0], [10.98, 1], [7.22, 1], [12.34, 1], [12.56, 1], [7.37, 0]];
    const items = [...A.map(([d]) => ({ dataset: 'A', density: d })), ...B.map(([d]) => ({ dataset: 'B', density: d }))];
    const out = [...A, ...B].map(([, o]) => o === 1);
    const m = densityMatchedShare(items, i => out[i], ['A', 'B'], 5, 5);
    expect(m.A).toBeCloseTo(0.7027417027417027, 10);
    expect(m.B).toBeCloseTo(0.4243386243386243, 10);
  });
  it('density matching with a geometry among the classes (the owner rule), datasets where every class applies', () => {
    expect(wantsDensityMatch(classColumns(REFS), 'regularity', 2)).toBe(true);
    expect(wantsDensityMatch(classColumns([nfr(), fp('dsA')]), 'regularity', 2)).toBe(false);
    expect(wantsDensityMatch(classColumns([nfr()]), 'always', 2)).toBe(true);
    expect(wantsDensityMatch(classColumns(REFS), 'off', 2)).toBe(false);
    const density = { dsA: { a1: 1, a2: 2, a3: 3, a4: 4, a6: 5, a7: 6 }, dsB: { b1: 1, b2: 2, b3: 5, b5: 6 } };
    const st = comboStats(folded, cols.map(c => c.short), ['dsA', 'dsB'], density, { bins: 2, minPerBin: 1 });
    expect(st.matched).toBe(true);
    expect(st.matchNote).toMatch(/FiberHMM/);
    expect(st.rows.find(r => r.key === '111')!.perDataset.dsA.matched).not.toBeUndefined();
    expect(st.byDataset.dsA.medianDensity).toBe(3.5);
  });
});

describe('parameters', () => {
  it('defaults, and bad values fall back', () => {
    expect(normalizeParams(undefined)).toEqual(CLASS_SELECT_DEFAULTS);
    expect(CLASS_SELECT_DEFAULTS.maxK).toBe(6);
    expect(normalizeParams({ maxK: 99, notCovered: 'weird', densityBins: 1 })).toMatchObject({ maxK: 8, notCovered: 'separate', densityBins: 2 });
  });
});

describe('the right-click menu', () => {
  it('heading with the selection, add or remove, the default filter first, cluster capped', () => {
    const e = classMenuEntries({ clicked: 'FP3', inSelection: false, selection: ['G1'], maxK: 6, defaultFilter: 'any' });
    expect(e[0]).toEqual({ kind: 'heading', label: 'Selected: G1' });
    const actions = e.flatMap(x => (x.kind === 'item' ? [x.action] : []));
    expect(actions).toEqual(['cs:add', 'cs:only', 'cs:filter-any', 'cs:filter-all', 'cs:filter-none', 'cs:cluster', 'cs:sort', 'cs:quantify', 'cs:hub', 'cs:clear']);
    const capped = classMenuEntries({ clicked: 'X', inSelection: true, selection: ['a', 'b', 'c', 'd', 'e', 'f', 'g'], maxK: 6, defaultFilter: 'all' });
    const cluster = capped.find(x => x.kind === 'item' && x.action === 'cs:cluster') as { disabled?: boolean; title?: string };
    expect(cluster.disabled).toBe(true);
    expect(cluster.title).toMatch(/up to 6/);
    expect(capped.some(x => x.kind === 'item' && x.action === 'cs:remove')).toBe(true);
  });
});

describe('selection model (store): undo steps, toggles, right-click', () => {
  beforeEach(resetStore);
  it('add / toggle / remove / only / clear are undo steps', () => {
    addClasses([geo()]);
    addClasses([fp('dsA'), fp('dsB')]);
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(3);
    const steps = useBrowserStore.getState()._historyStack.length;
    expect(steps).toBeGreaterThanOrEqual(2);
    toggleClasses([fp('dsA'), fp('dsB')]);
    expect(useBrowserStore.getState().selectedFeatures.map(f => f.kind)).toEqual(['nuc-geometry']);
    toggleClasses([nfr()]);
    onlyClasses([nfr()]);
    expect(useBrowserStore.getState().selectedFeatures.map(featureKey)).toEqual([featureKey(nfr())]);
    useBrowserStore.getState().undo();
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(2);
    useBrowserStore.getState().redo();
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(1);
    removeClasses([nfr()]);
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(0);
    addClasses([nfr()]);
    clearClasses();
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(0);
  });
  it('shift / cmd-click toggles without a menu; a plain click is left to the track', () => {
    expect(toggleOnModifier({ shiftKey: false, metaKey: false, ctrlKey: false }, [nfr()])).toBe(false);
    expect(toggleOnModifier({ shiftKey: false, metaKey: true, ctrlKey: false }, [nfr()])).toBe(true);
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(1);
    expect(useTrackMenuStore.getState().menu).toBeNull();
  });
  it('right-click selects the class and opens the track menu with the class actions', () => {
    const ev = { preventDefault: vi.fn(), stopPropagation: vi.fn(), clientX: 10, clientY: 20, currentTarget: null } as unknown as MouseEvent;
    openClassMenu(ev, { panelId: 'pA', type: 'nfr-variants' }, [nfr()]);
    expect(ev.preventDefault).toHaveBeenCalled();
    expect(useBrowserStore.getState().selectedFeatures.map(featureKey)).toEqual([featureKey(nfr())]);
    const menu = useTrackMenuStore.getState().menu!;
    expect(menu).toMatchObject({ panelId: 'pA', type: 'nfr-variants', x: 10, y: 20 });
    expect(menu.own!.some(e => e.kind === 'item' && e.action === 'cs:remove')).toBe(true);
    menu.onOwn!('cs:clear');
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(0);
  });
  it('the selection is saved with the session form of the state', async () => {
    addClasses([nfr(), geo()]);
    const { serializeState } = await import('../../stores/historySlice');
    const saved = serializeState(useBrowserStore.getState()) as { selectedFeatures: FeatureRef[]; featureHub?: { selectedFeatures?: FeatureRef[] } };
    // legacy refs in the 3.0.x key; hub refs (a geometry) kept in the hub's extension (sessions stay readable by 3.0.x)
    expect(saved.selectedFeatures.map(f => f.id)).toContain('N2:V1');
    expect((saved.featureHub?.selectedFeatures ?? saved.selectedFeatures).map(f => f.id)).toEqual(['N2:V1', 'geometry:G1']);
  });
});

describe('actions on reads', () => {
  beforeEach(resetStore);
  it('Cluster into combinations applies the pattern groups (not covered apart) as one step', async () => {
    useBrowserStore.setState({ selectedFeatures: REFS } as never);
    api.states = statesOf(REFS, BY_DS, DSETS);
    const out = await clusterClasses();
    expect(out.error).toBeNull();
    expect(out.groups![0]).toEqual({ label: 'G1+ FP3+ N2 V1+', count: 4 });
    expect(out.groups!.at(-1)).toEqual({ label: 'Not covered', count: 2 });
    const s = useBrowserStore.getState();
    expect(Object.keys(s.clusterAssignments.dsA ?? {})).toHaveLength(7);
    expect(Object.values(s.clusterGroupLabels.dsA ?? {})).toContain('Not covered');
  });
  it('only the reads the target panels show number the combinations (merge audit 63 Codex 32 r3 #14)', async () => {
    useBrowserStore.setState({ selectedFeatures: REFS, filteredReadIds: { dsA: new Set(['a3', 'a4', 'a5', 'a6', 'a7']) } } as never);
    api.states = statesOf(REFS, BY_DS, DSETS);
    const out = await clusterClasses();
    expect(out.error).toBeNull();
    const top = out.groups!.find(g => g.label === 'G1+ FP3+ N2 V1+');
    expect(top?.count).toBe(2);                     // b1, b5: the filtered-out a1, a2 count nowhere
    expect(out.groups!.reduce((n, g) => n + g.count, 0)).toBe(10);
  });
  it('refuses more classes than the cap, saying why', async () => {
    useBrowserStore.setState({ selectedFeatures: REFS, classSelectParams: { ...CLASS_SELECT_DEFAULTS, maxK: 2 } } as never);
    expect((await clusterClasses()).error).toMatch(/up to 2/);
  });
  it('Filter with all keeps the reads with every class (per dataset, its own refs)', async () => {
    useBrowserStore.setState({ selectedFeatures: REFS } as never);
    api.states = statesOf(REFS, BY_DS, DSETS);
    expect(await filterClasses('all')).toBeNull();
    const f = useBrowserStore.getState().filteredReadIds;
    expect([...(f.dsA ?? [])].sort()).toEqual(['a1', 'a2']);
    expect([...(f.dsB ?? [])].sort()).toEqual(['b1', 'b5']);
  });
  it('Filter to exactly one combination', async () => {
    useBrowserStore.setState({ selectedFeatures: REFS } as never);
    api.states = statesOf(REFS, BY_DS, DSETS);
    expect(await filterExactCombination('101', 'G1+ FP3− N2 V1+')).toBeNull();
    const f = useBrowserStore.getState().filteredReadIds;
    expect([...(f.dsA ?? [])]).toEqual([]);
    expect([...(f.dsB ?? [])]).toEqual(['b2']);
  });
  it('without a selection, says how to select', async () => {
    expect(await runClassAction('cs:cluster')).toMatch(/right-click a class/);
  });
});

describe('the feature hub', () => {
  beforeEach(resetStore);
  const fpSet: FeatureSet = {
    setId: 'browser:fp-class:job-fp', typeId: 'fp.class', type: { typeId: 'fp.class', module: 'fp', label: 'Footprint class', plural: 'Footprint classes',
      provides: ['hit', 'state'], anchor: 'centre', zeroWidth: false, scores: [] },
    frame: { kind: 'linear', chrom: 'chrS' }, datasets: ['dsA', 'dsB'], groups: [], coverage: { territory: 'view' }, status: 'complete',
    provenance: { producer: 'browser', module: 'find-classes', inputs: [], units: 'regions' },
    source: { kind: 'inline', hits: [{ hitId: 'fp-class:job-fp:fam3', setId: 'browser:fp-class:job-fp', typeId: 'fp.class', frame: { kind: 'linear', chrom: 'chrS' },
      chrom: 'chrS', start: 2000, end: 2040, anchor: 2020, label: 'fam3', scores: {}, legacyRefs: [fp('dsA'), fp('dsB')] }] },
  };
  it('a class becomes its hub entry: its own (geometry) or the provider hit holding its refs (Find classes)', () => {
    const cols = classColumns(REFS);
    expect(hubEntryFor(cols[0], [])!.hitId).toBe('geometry:G1');
    const e = hubEntryFor(cols[1], [fpSet])!;
    expect(e).toMatchObject({ setId: 'browser:fp-class:job-fp', hitId: 'fp-class:job-fp:fam3', hasStates: true });
    expect(hubEntryFor(cols[2], [fpSet])).toBeNull();
  });
  it('Send to hub adds the entries it finds and says which it could not', () => {
    registerHubProvider({ id: 'test-fp', sets: () => [fpSet] });
    useBrowserStore.setState({ selectedFeatures: REFS } as never);
    const note = sendClassesToHub(false);
    expect(useBrowserStore.getState().featureHub.selected.map(h => h.hitId)).toEqual(expect.arrayContaining(['geometry:G1', 'fp-class:job-fp:fam3']));
    expect(note).toMatch(/not listed in the hub for this view: N2 V1/);
    registerHubProvider({ id: 'test-fp', sets: () => [] });
  });
  it('pairwise: one typed M1 run per type pair, the span as the pair distance', () => {
    const cols = classColumns(REFS);
    expect(pairRuns(cols).map(r => `${r.a}×${r.b}`)).toEqual(['nuc.geometry×fp.class', 'nuc.geometry×nfr.variant', 'fp.class×nfr.variant']);
    expect(pairRuns([{ typeId: 'fp.class' }, { typeId: 'fp.class' }, { typeId: 'nfr.variant' }]).map(r => `${r.a}×${r.b}`))
      .toEqual(['fp.class×fp.class', 'fp.class×nfr.variant']);
    const entries = [geoHit(), hubEntryFor(cols[1], [fpSet]), null];
    const plan = pairRequests(cols, entries, 'chrS', ['dsA', 'dsB'], 0);
    expect(plan.missing).toEqual(['N2 V1']);
    expect(plan.requests).toHaveLength(1);
    const r = plan.requests[0];
    expect(r).toMatchObject({ mode: 'M1', group: { kind: 'dataset' }, datasets: ['dsA', 'dsB'] });
    expect(r.a.typeId).toBe('nuc.geometry');
    expect(r.b!.typeId).toBe('fp.class');
    expect(r.b!.hits![0].hubHit!.legacyRefs).toHaveLength(2);
    expect(r.options!.maxDistance).toBe(selectionSpan([cols[0], cols[1]]));
  });
  it('the pair matrix reads the runs back, and says why a pair has no number', () => {
    const cols = classColumns([geo(), fp('dsA'), { ...fp('dsA', 'fam4', 'Class 4'), start: 2010, end: 2050 }]);
    const entries = [geoHit(), { ...geoHit('fp-class:job-fp:fam3'), typeId: 'fp.class' }, { ...geoHit('fp-class:job-fp:fam4'), typeId: 'fp.class' }];
    const run = (a: string, b: string, anchors: unknown[]): AssocRun => ({ id: a + b, createdAt: '', label: pairRunLabel(cols, a, b), status: 'complete',
      definition: { mode: 'M1', a: { kind: 'inline', typeId: a }, b: { kind: 'inline', typeId: b }, scope: { kind: 'view' } },
      result: { status: 'ok', mode: 'M1', anchors: anchors as never } });
    const runs = [
      run('nuc.geometry', 'fp.class', [{ id: 'x', a: 'geometry:G1', b: 'fp-class:job-fp:fam3', estimate: 2.5, lo: 1.2, hi: 5, p: 0.01, q: 0.02, n: 40, table: [10, 5, 5, 20] }]),
      run('fp.class', 'fp.class', []),
    ];
    // Runs read under other read filters are history, not cells (merge audit 63 Codex r1 #11; the query is required, r2 #9).
    const under = (q: string) => runs.map(r => ({ ...r, definition: { ...r.definition, readQuery: q } }));
    const m = pairMatrix(cols, entries, under('?q'), '?q');
    expect(m.map(c => c.status)).toEqual(['ok', 'few', 'overlap']);
    expect(m[0]).toMatchObject({ or: 2.5, n: 40 });
    expect(pairMatrix(cols, entries, [], '?q')[0].status).toBe('pending');
    // ... and under another Spanning view (Codex 321 r1 #10): a run's view is part of its population.
    const spanned = runs.map(r => ({ ...r, definition: { ...r.definition, readQuery: '?q', view: { chrom: 'chrS', start: 1, end: 9 } } }));
    expect(pairMatrix(cols, entries, spanned, '?q', pairViewKey({ chrom: 'chrS', start: 1, end: 9 }))[0].status).toBe('ok');
    expect(pairMatrix(cols, entries, spanned, '?q', pairViewKey({ chrom: 'chrS', start: 1, end: 99 }))[0].status).toBe('pending');
    expect(pairMatrix(cols, entries, spanned, '?q')[0].status).toBe('pending');
    // ... and a run of a hit whose state definition changed since (an edited hit keeping its id): history (r2 #9).
    const withHits = (spec: Record<string, unknown>) => under('?q').map(r => ({ ...r, definition: { ...r.definition,
      a: { ...r.definition.a, hits: [{ hitId: 'geometry:G1', chrom: 'chrS', start: 3000, end: 4500, anchor: 3750, hubHit: { ...geoHit(), stateSpec: spec } }] } } }));
    expect(pairMatrix(cols, entries, withHits({ kind: 'nuc-geometry', geometryId: 'g1' }), '?q')[0].status).toBe('ok');
    expect(pairMatrix(cols, entries, withHits({ kind: 'nuc-geometry', geometryId: 'g2' }), '?q')[0].status).toBe('pending');
    expect(pairMatrix(cols, entries, under('?max_terminal_gap=500'), '?max_terminal_gap=500')[0]).toMatchObject({ status: 'ok', or: 2.5 });
    expect(pairMatrix(cols, entries, under('?max_terminal_gap=500'), '?max_terminal_gap=200')[0].status).toBe('pending');
    // ... and the reads hidden with Hide read (merge audit 63 Codex r2 #5): a run read without other hidden reads is history.
    const hid = under('?q').map(r => ({ ...r, definition: { ...r.definition, hidden_reads: { dsA: ['r1'] } } }));
    expect(pairMatrix(cols, entries, hid, '?q', 'null', assocHiddenKey({ dsA: ['r1'] }))[0].status).toBe('ok');
    expect(pairMatrix(cols, entries, hid, '?q')[0].status).toBe('pending');
    expect(pairMatrix(cols, entries, under('?q'), '?q', 'null', assocHiddenKey({ dsA: ['r1'] }))[0].status).toBe('pending');
    expect(pairMatrix(cols, entries, runs, '?max_terminal_gap=200')[0].status).toBe('pending');   // a run with no record
  });
  it('a pair plan reads one population: every run carries the filters at its start (merge audit 63 Codex r1 #11)', async () => {
    const { useAssocJob } = await import('../hub/assocJob');
    const { runPairRequests } = await import('./pairwise');
    const sent: Array<string | undefined> = [];
    let n = 0;
    const submit = vi.fn(async (req: { readQuery?: string }) => {
      sent.push(req.readQuery);
      useBrowserStore.setState({ terminalGapThreshold: 200 } as never);     // a Max gap change mid-plan
      useAssocJob.setState({ job: { job_id: `j${n++}`, status: 'complete' } as never });
    });
    const prev = useAssocJob.getState().submit;
    useAssocJob.setState({ submit } as never);
    try {
      useBrowserStore.setState({ terminalGapThreshold: 500 } as never);
      const req = { mode: 'M1', a: { kind: 'inline' }, scope: { kind: 'view' } } as never;
      expect(await runPairRequests([req, req])).toBeNull();
      expect(sent).toHaveLength(2);
      expect(sent[0]).toBe(sent[1]);
      expect(new URLSearchParams(sent[0]!.slice(1)).get('max_terminal_gap')).toBe('500');
    } finally {
      useAssocJob.setState({ submit: prev } as never);
      useBrowserStore.setState({ terminalGapThreshold: 500 } as never);
    }
  });
});
