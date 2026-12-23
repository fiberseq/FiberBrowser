// A selected geometry across the panel's re-analysis (feat/class-select): when only the reads changed (a read filter,
// a grouping) and the new run does not find it again, it stays selected, unchanged, marked not available here; the
// selection bar lists it under "not here" and Cluster / Sort / Filter leave it out. Synthetic fixtures only.
import '../../lab/testSetup';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { featureKey, normalizeFeatureRefs } from '../../stores/featureStore';
import { featuresInView } from '../../utils/featureClustering';
import { addClasses, selectedColumns } from '../classSelect/actions';
import { CLASS_SELECT_DEFAULTS } from '../classSelect/model';
import { dropGeoSelection, geoFeatureRef, GEO_NOT_HERE, reconcileGeoSelection, registerGeometryFeatures } from './geoHub';
import type { NucGeoRun } from './geoRuns';

registerGeometryFeatures();

const row = (geometryId: string, start: number, end: number) => ({
  id: 'G1', kind: 'high', number: 1, rootNumber: 1, geometryId, start, end, width: end - start, openLeft: false, openRight: false,
  molecules: 30, patches: 31, startMad: 100, endMad: 100, score: 4, period: 0, parent: null, parentIndex: null, children: [],
  perObservation: { a: { molecules: 100, full: 20, partial: 0, callable: 90, fullShare: 0.2, partialShare: 0, score: 4 } }, densityMatched: {},
});
const run = (observations: string[], g: ReturnType<typeof row> | null, settings: Record<string, unknown> = { fold: 'near' }): NucGeoRun => ({
  panelId: 'nuc1',
  request: { observations: observations.map(o => ({ obsId: o })), patches: settings } as never,
  result: { window: { chrom: 'chrS', start: 1000, end: 9000 }, params: { patch: {}, geometry: { tol_bp: 500 }, view: {} },
    geometries: g ? [g] : [], nested: [], stack: [], assignments: {}, errors: {}, nMolecules: 100, nPatches: 10 } as never,
  datasets: ['dsA'], seriesDataset: { a: 'dsA' }, origin: null, updatedAt: 0,
});

const ALL = run(['a', 'b'], row('G1_a', 4000, 9000));
const ref0 = () => geoFeatureRef(useBrowserStore.getState(), ALL, ALL.result.geometries[0], 0);
const sel = () => useBrowserStore.getState().selectedFeatures;

beforeEach(() => {
  useBrowserStore.setState({
    datasets: [{ id: 'dsA', label: 'A', available_layers: {} }], panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'dsA', subTracks: [] }],
    chrom: 'chrS', start: 1000, end: 9000, selectedFeatures: [], filteredReadIds: {}, readFilterSources: {},
    _historyStack: [], _historyPointer: -1, classSelectParams: CLASS_SELECT_DEFAULTS,
  } as never);
});

describe('a selected geometry across the panel\'s re-analysis', () => {
  it('only the reads changed and it is not found again: kept (same identity), not available here, left out of the actions', () => {
    addClasses([ref0()]);
    const key = featureKey(sel()[0]);
    // the filtered reads' run: same settings, other observations; the geometry moved beyond the tolerance, new id
    reconcileGeoSelection(run(['a'], row('G1_b', 4700, 9000)));
    expect(sel()).toHaveLength(1);
    expect(featureKey(sel()[0])).toBe(key);
    expect(sel()[0].notHere).toBe(GEO_NOT_HERE);
    expect(sel()[0].hubHit?.stateSpec).toEqual(ref0().hubHit?.stateSpec);     // its request: replayed as it was
    expect(featuresInView().features).toHaveLength(0);                          // Cluster / Sort / Filter leave it out
    const { columns, elsewhere } = selectedColumns();
    expect(columns).toHaveLength(0);
    expect(elsewhere.map(c => c.short)).toEqual(['G1']);                        // the bar's "+1 not here"
    // the mark is kept with the selection (sessions, snapshots), not part of the identity
    expect(normalizeFeatureRefs(sel())[0].notHere).toBe(GEO_NOT_HERE);
  });

  it('a run with no geometry at all over the same settings also keeps it, not available here', () => {
    addClasses([ref0()]);
    dropGeoSelection('nuc1', run(['a'], null).request);
    expect(sel()[0].notHere).toBe(GEO_NOT_HERE);
    // other settings: nothing to replay it with, dropped
    dropGeoSelection('nuc1', run(['a'], null, { fold: 'all' }).request);
    expect(sel()).toHaveLength(0);
  });

  it('found again (the filter undone, a later run): available again, the mark cleared', () => {
    addClasses([ref0()]);
    reconcileGeoSelection(run(['a'], row('G1_b', 4700, 9000)));
    expect(sel()[0].notHere).toBeTruthy();
    reconcileGeoSelection(ALL);
    expect(sel()[0].notHere).toBeUndefined();
    expect(featuresInView().features.map(featureKey)).toEqual([featureKey(ref0())]);
  });

  it('matched within the tolerance: follows the new run, available', () => {
    addClasses([ref0()]);
    reconcileGeoSelection(run(['a'], row('G1_c', 4100, 8900)));
    expect(sel()).toHaveLength(1);
    expect(sel()[0].notHere).toBeUndefined();
    expect(featuresInView().features).toHaveLength(1);
  });

  it('the settings changed and it is gone: dropped (the server refuses its replay)', () => {
    addClasses([ref0()]);
    reconcileGeoSelection(run(['a', 'b'], row('G1_d', 6000, 8000), { fold: 'all' }));
    expect(sel()).toHaveLength(0);
  });

  it('undo and redo: the selection steps come back, the mark follows the runs', () => {
    addClasses([ref0()]);
    useBrowserStore.getState().setFilteredReadIds('dsA', new Set(['r1']), { target: 'analysis-filter', label: 'test filter' });
    useBrowserStore.getState().pushSnapshot('Filter: test');
    reconcileGeoSelection(run(['a'], row('G1_b', 4700, 9000)));             // the panel re-analyses the filtered reads
    expect(sel()[0].notHere).toBeTruthy();
    useBrowserStore.getState().undo();                                         // back before the filter
    expect(sel()).toHaveLength(1);
    expect(sel()[0].notHere).toBeUndefined();
    expect(featuresInView().features).toHaveLength(1);
    useBrowserStore.getState().redo();                                         // the filter again: still selected
    expect(sel().map(featureKey)).toEqual([featureKey(ref0())]);
    reconcileGeoSelection(run(['a'], row('G1_b', 4700, 9000)));
    expect(sel()[0].notHere).toBe(GEO_NOT_HERE);
    useBrowserStore.getState().undo();
    useBrowserStore.getState().undo();                                         // before the selection
    expect(sel()).toHaveLength(0);
  });
});
