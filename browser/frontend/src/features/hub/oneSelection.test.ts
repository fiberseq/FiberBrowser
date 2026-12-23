/** HUB_32 P2, one selection: selectedFeatures is canonical, the hub selection derived from it; load conversion,
 * dual-write, undo steps, the not-combinable rule and Use as › Cluster regions. */
import '../../lab/testSetup';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { featureHere, featureKey, type FeatureRef } from '../../stores/featureStore';
import { applyImportedState, collectFrontendState } from '../../api/session';
import { featuresInView } from '../../utils/featureClustering';
import { clusterBasis } from '../../utils/clusterTargets';
import { sameChrom } from '../../utils/chromAliases';
import { EMPTY_HUB, hitSelectionEntry, type HubSelected } from './hubState';
import { restoreHubOnly } from './migration';
import { deriveHubSelection, entryKey, entryRefs, forgetEntries } from './selectionModel';
import { clickHubEntry, hubSelection, setHubSelection } from './hubSelectionStore';
import { sameSel } from './hubShellContext';
import { classColumns } from '../classSelect/model';
import type { FeatureHit, FeatureSet } from './types';

const initial = useBrowserStore.getState();
const plain = <T,>(v: T): T => JSON.parse(JSON.stringify(v));
function reset() {
  forgetEntries();
  useBrowserStore.setState({ ...initial, chrom: 'chrT', start: 0, end: 10_000, featureHub: EMPTY_HUB, selectedFeatures: [],
    selectedPeaks: new Set(), peakModes: {}, _historyStack: [], _historyPointer: -1 } as never);
}
beforeEach(reset);

// ---------------------------------------------------------------- one set per provider shape
function set(setId: string, typeId: string, hits: FeatureHit[], o: { datasets?: string[]; provides?: string[]; kind?: 'browser' | 'scan' } = {}): FeatureSet {
  return {
    setId, typeId, type: { typeId, module: typeId.split('.')[0], label: typeId, plural: typeId, provides: (o.provides ?? ['hit', 'state']) as never,
      anchor: 'centre', zeroWidth: false, scores: [] },
    frame: { kind: 'linear', chrom: 'chrT' }, datasets: o.datasets ?? ['dsA', 'dsB'], groups: [], coverage: { territory: 'view' }, status: 'complete',
    provenance: { producer: o.kind === 'scan' ? 'scan' : 'browser', module: 't', inputs: [], units: 'view' },
    source: o.kind === 'scan' ? { kind: 'scan', scanId: 's1' } as never : { kind: 'inline', hits },
  } as FeatureSet;
}
function hit(setId: string, hitId: string, typeId: string, start: number, extra: Partial<FeatureHit> = {}): FeatureHit {
  return { setId, hitId, typeId, frame: { kind: 'linear', chrom: 'chrT' }, chrom: 'chrT', start, end: start + 40, anchor: start + 20,
    label: hitId.split(':').pop(), scores: { prevalence: 0.4 }, ...extra } as FeatureHit;
}
const fpRef = (ds: string, fam = 'fam3', start = 2000): FeatureRef => ({ kind: 'fp-class', source: 'job1', id: fam, datasetId: ds, chrom: 'chrT', start, end: start + 40, label: fam });

const fpSet = set('browser:fp-class:job1', 'fp.class', [hit('browser:fp-class:job1', 'fp-class:job1:fam3', 'fp.class', 2000, { legacyRefs: [fpRef('dsA'), fpRef('dsB')] })]);
const svRef: FeatureRef = { kind: 'sv', source: 'dsA', id: 'D:3000:500', datasetId: 'dsA', chrom: 'chrT', start: 3000, end: 3500 };
const svSet = set('browser:sv', 'var.sv', [hit('browser:sv', 'sv:chrT:D:3000:500', 'var.sv', 3000, { stateSpec: { kind: 'sv', t: 'D', length: 500 }, legacyRefs: [svRef] })]);
const peakSet = set('browser:peaks:r1', 'peaks.peak', [hit('browser:peaks:r1', 'peak:r1:4000', 'peaks.peak', 4000, { stateSpec: { kind: 'open' } })]);
const geoSet = set('browser:nuc-geometry:p1', 'nuc.geometry', [hit('browser:nuc-geometry:p1', 'geometry:G1', 'nuc.geometry', 5000, { stateSpec: { kind: 'nuc-geometry', geometryId: 'G1', request: {} } })]);
const diffSet = set('browser:diff:dsA', 'var.diff', [hit('browser:diff:dsA', 'd1', 'var.diff', 6000, { stateSpec: { kind: 'difference', target: {} } })], { datasets: ['dsA'] });
const scanSet = set('hub:abc:fp', 'fp.tfsite', [hit('hub:abc:fp', 'h1', 'fp.tfsite', 7000)], { kind: 'scan', datasets: ['dsA'] });
// A scan type that declares hits only: selectable, not combinable.
const statelessSet = set('hub:abc:mark', 'mark.site', [hit('hub:abc:mark', 'm1', 'mark.site', 8000)], { kind: 'scan', provides: ['hit'], datasets: ['dsA'] });
const SETS = [fpSet, svSet, peakSet, geoSet, diffSet, scanSet, statelessSet];
const hitOf = (s: FeatureSet) => ((s.source as { hits?: FeatureHit[] }).hits ?? [hit(s.setId, s.setId === scanSet.setId ? 'h1' : 'm1', s.typeId, s.setId === scanSet.setId ? 7000 : 8000)])[0];
const entryOf = (s: FeatureSet) => hitSelectionEntry(s, hitOf(s));

describe('entry -> refs -> entry, per provider', () => {
  for (const s of SETS) it(`${s.typeId}: keeps its hub identity, per-read states and count`, () => {
    const e = entryOf(s);
    setHubSelection([e]);
    const refs = useBrowserStore.getState().selectedFeatures;
    expect(refs.length).toBe(e.legacyRefs?.length && !e.stateSpec ? e.legacyRefs.length : 1);
    const view = hubSelection();
    expect(view).toHaveLength(1);
    expect(entryKey(view[0])).toBe(entryKey(e));
    expect(view[0].hasStates).toBe(e.hasStates);
    expect(sameSel(view[0], s, hitOf(s))).toBe(true);
    expect(useBrowserStore.getState().featureHub.selected).toBe(view);   // the mirror
    // Without the remembered entry (a class picked in its track, a reload): the provider identity, same hasStates.
    forgetEntries();
    const again = deriveHubSelection(plain(refs));
    expect(again.map(entryKey)).toEqual([entryKey(e)]);
    expect(again[0].hasStates).toBe(e.hasStates);
  });
  it('a two-dataset Find classes family is one hub hit (one class column) over two refs', () => {
    setHubSelection([entryOf(fpSet)]);
    const refs = useBrowserStore.getState().selectedFeatures;
    expect(refs.map(r => r.datasetId)).toEqual(['dsA', 'dsB']);
    expect(refs.every(r => !r.hubHit)).toBe(true);   // the class-track identity
    expect(classColumns(refs)).toHaveLength(1);
    expect(hubSelection()[0].scores).toEqual({ prevalence: 0.4 });
  });
});

describe('one selection', () => {
  it('a class right-clicked in its track is selected in the hub, and a hub row click is a class pick', () => {
    useBrowserStore.getState().setSelectedFeatures([fpRef('dsA'), fpRef('dsB')]);
    expect(hubSelection().map(entryKey)).toEqual([entryKey(entryOf(fpSet))]);
    expect(sameSel(hubSelection()[0], fpSet, hitOf(fpSet))).toBe(true);
    // A plain click on another row: it alone (the class goes, as a plain click replaces a selection).
    clickHubEntry(entryOf(peakSet), false);
    expect(hubSelection().map(h => h.hitId)).toEqual(['peak:r1:4000']);
    // Shift-click adds, shift-click again removes.
    clickHubEntry(entryOf(fpSet), true);
    expect(useBrowserStore.getState().selectedFeatures.map(r => r.kind)).toEqual(['peaks-peak', 'fp-class', 'fp-class']);
    clickHubEntry(entryOf(peakSet), true);
    expect(hubSelection().map(h => h.hitId)).toEqual(['fp-class:job1:fam3']);
    // A plain click on the only selected hit clears.
    clickHubEntry(hubSelection()[0], false);
    expect(useBrowserStore.getState().selectedFeatures).toEqual([]);
  });
  it('one dataset of a family deselected in its track: the hub hit stays, over that dataset only', () => {
    setHubSelection([entryOf(fpSet)]);
    useBrowserStore.getState().setSelectedFeatures([fpRef('dsB')]);
    const [h] = hubSelection();
    expect(entryKey(h)).toBe(entryKey(entryOf(fpSet)));
    expect(h.legacyRefs!.map(r => r.datasetId)).toEqual(['dsB']);
    expect(h.datasets).toEqual(['dsB']);
  });
  it('setFeatureHub({ selected }) writes selectedFeatures; a function patch sees the current hub view', () => {
    useBrowserStore.getState().setFeatureHub({ selected: [entryOf(scanSet)] });
    expect(useBrowserStore.getState().selectedFeatures.map(featureKey)).toEqual(entryRefs(entryOf(scanSet)).map(featureKey));
    useBrowserStore.getState().setFeatureHub(h => ({ selected: [...h.selected, entryOf(geoSet)] }));
    expect(hubSelection().map(h => h.hitId)).toEqual(['h1', 'geometry:G1']);
  });
  it('hits without per-read states stay selected and shown, but Cluster, Sort and Filter leave them out', () => {
    const stateless = entryOf(statelessSet);
    expect(stateless.hasStates).toBe(false);
    setHubSelection([stateless, entryOf(scanSet)]);
    const refs = useBrowserStore.getState().selectedFeatures;
    expect(refs).toHaveLength(2);
    expect(hubSelection()).toHaveLength(2);
    expect(refs.map(r => featureHere(r, 'chrT', sameChrom))).toEqual([false, true]);
    expect(featuresInView().features.map(r => r.id)).toEqual(['h1']);
    expect(clusterBasis(useBrowserStore.getState()).features.map(r => r.id)).toEqual(['h1']);
  });
  it('states requests send a hub entry only when it carries a stateSpec (as selectionRefs did)', async () => {
    const { stateRefBody } = await import('../../api/features');
    expect(stateRefBody(entryRefs(entryOf(scanSet))[0])).not.toHaveProperty('hub_hit');
    expect(stateRefBody(entryRefs(entryOf(peakSet))[0])).toHaveProperty('hub_hit');
  });
});

// ---------------------------------------------------------------- sessions
const viewport = { chrom: 'chrT', start: 0, end: 10_000 };
function restore(frontend: Record<string, unknown>) {
  applyImportedState({ success: true, viewport, datasets: [], frontend: plain(frontend) });
}
const keys = (refs: FeatureRef[]) => refs.map(featureKey).sort();

describe('sessions: load conversion and dual-write', () => {
  const savedHub = (selected: HubSelected[]) => ({ ...plain(EMPTY_HUB), selected: plain(selected) });

  it('a 3.0.x-shaped session with only featureHub.selected: converted to selectedFeatures', () => {
    restore({ featureHub: savedHub([entryOf(fpSet)]) });
    expect(keys(useBrowserStore.getState().selectedFeatures)).toEqual(keys([fpRef('dsA'), fpRef('dsB')]));
    expect(hubSelection().map(entryKey)).toEqual([entryKey(entryOf(fpSet))]);
  });
  it('a 3.1.0 session with only featureHub.selected (scan hit, class, stateless hit): converted, scores kept', () => {
    const selected = [entryOf(scanSet), entryOf(fpSet), entryOf(statelessSet)];
    restore({ selectedFeatures: [], featureHub: { ...savedHub(selected), selectedFeatures: undefined } });
    const s = useBrowserStore.getState();
    expect(keys(s.selectedFeatures)).toEqual(keys(selected.flatMap(entryRefs)));
    expect(hubSelection().map(entryKey)).toEqual(selected.map(entryKey));
    expect(hubSelection()[1].scores).toEqual({ prevalence: 0.4 });
    expect(hubSelection()[2].hasStates).toBe(false);
    expect(s.featureHub.selected).toBe(hubSelection());
  });
  it('a 3.1.0 session with both: selectedFeatures wins (its hub-only selection is not merged in)', () => {
    restore({ selectedFeatures: [fpRef('dsA')], featureHub: savedHub([entryOf(scanSet)]) });
    expect(keys(useBrowserStore.getState().selectedFeatures)).toEqual(keys([fpRef('dsA')]));
    expect(hubSelection().map(h => h.hitId)).toEqual(['fp-class:job1:fam3']);
  });
  it('a 3.2 session with both: saved with the hub view for 3.1.x readers, restored as the same selection', () => {
    setHubSelection([entryOf(fpSet), entryOf(scanSet), entryOf(statelessSet)]);
    const before = useBrowserStore.getState().selectedFeatures;
    const saved = plain(collectFrontendState()) as Record<string, any>;
    // 3.0.x reads the top-level list: legacy identities only. 3.1.x reads both of the hub's keys.
    expect(keys(saved.selectedFeatures)).toEqual(keys([fpRef('dsA'), fpRef('dsB')]));
    expect(saved.featureHub.selectedFeatures).toHaveLength(4);
    expect(saved.featureHub.selected.map(entryKey)).toEqual(hubSelection().map(entryKey));
    // 3.1.x leaves out notHere refs, not stateless ones: the stateless hit is marked in the file only.
    expect(saved.featureHub.selectedFeatures.filter((r: FeatureRef) => r.notHere).map((r: FeatureRef) => r.id)).toEqual(['m1']);
    reset();
    restore(saved);
    expect(keys(useBrowserStore.getState().selectedFeatures)).toEqual(keys(before));
    expect(useBrowserStore.getState().selectedFeatures.some(r => r.notHere)).toBe(false);   // the mark is dropped
    expect(hubSelection().map(entryKey)).toEqual(saved.featureHub.selected.map(entryKey));
    // A 3.1.x reader: the dual-written hub list restores as its own hub selection.
    expect(restoreHubOnly({ featureHub: { selected: saved.featureHub.selected } }).selectedFeatures).toHaveLength(4);
  });
  it('undo steps carry selectedFeatures only; undo restores the selection and its hub view', () => {
    const s = useBrowserStore.getState();
    s.pushSnapshot('empty');
    setHubSelection([entryOf(scanSet)]);
    useBrowserStore.getState().pushSnapshot('one hit');
    const top = useBrowserStore.getState()._historyStack.at(-1)!.state as unknown as Record<string, any>;
    expect(top.featureHub.selected).toEqual([]);
    expect(top.featureHub.selectedFeatures).toHaveLength(1);
    setHubSelection([]);
    useBrowserStore.getState().pushSnapshot('cleared');
    useBrowserStore.getState().undo();
    expect(hubSelection().map(h => h.hitId)).toEqual(['h1']);
    expect(useBrowserStore.getState().featureHub.selected.map(h => h.hitId)).toEqual(['h1']);
  });
  it('an old undo step with only a hub selection converts on restore', () => {
    const out = restoreHubOnly({ selectedFeatures: [], featureHub: { selected: plain([entryOf(geoSet)]) } });
    expect((out.selectedFeatures as FeatureRef[]).map(r => r.id)).toEqual(['geometry:G1']);
  });
});

describe('Use as › Cluster regions', () => {
  it('the hub hits become the selected peaks (the selection hands over); a refusal puts the selection back', async () => {
    const { asClusterRegions } = await import('./actions');
    const { DEFAULT_PEAK_RULES } = await import('../../types/peak');
    useBrowserStore.setState({ clusterPeakMode: 'accessibility' as never, panels: [] as never,
      peakRules: DEFAULT_PEAK_RULES.map(r => ({ ...r })), peaksByRule: {}, selectedPeaks: new Set(), peakModes: {} } as never);
    setHubSelection([entryOf(scanSet)]);
    expect(await asClusterRegions(hubSelection(), false)).toBeNull();
    expect(useBrowserStore.getState().selectedFeatures).toEqual([]);
    expect(useBrowserStore.getState().selectedPeaks.size).toBe(1);
    // Custom rule off: refused, nothing changed.
    setHubSelection([entryOf(scanSet)]);
    useBrowserStore.setState({ peakRules: DEFAULT_PEAK_RULES.map(r => ({ ...r, enabled: r.source === 'custom' ? false : r.enabled })) } as never);
    expect(await asClusterRegions(hubSelection(), false)).toMatch(/Custom peak rule/);
    expect(hubSelection().map(h => h.hitId)).toEqual(['h1']);
  });
});

describe('a hub patch that passes the hub view back unchanged', () => {
  it('keeps the selectedFeatures array (no downstream restart)', () => {
    setHubSelection([entryOf(fpSet), entryOf(scanSet)]);
    const before = useBrowserStore.getState().selectedFeatures;
    useBrowserStore.getState().setFeatureHub(h => ({ selected: h.selected, ui: { ...h.ui, minPrevalence: 0.3 } }));
    expect(useBrowserStore.getState().selectedFeatures).toBe(before);
    expect(useBrowserStore.getState().featureHub.ui.minPrevalence).toBe(0.3);
  });
});

describe('hub outlines over the reads', () => {
  it('only for hub-only hits: a class, NFR or geometry its own track marks gets none (no box over the track)', async () => {
    const { hubOutlinesEntry } = await import('./selectionModel');
    const { registerGeometryFeatures } = await import('../nucleosomes/geoHub');
    registerGeometryFeatures();
    expect(hubOutlinesEntry(entryOf(fpSet))).toBe(false);
    expect(hubOutlinesEntry(entryOf(geoSet))).toBe(false);
    expect(hubOutlinesEntry(entryOf(scanSet))).toBe(true);
    expect(hubOutlinesEntry(entryOf(peakSet))).toBe(true);
  });
});
