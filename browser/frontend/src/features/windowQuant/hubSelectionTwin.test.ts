/**
 * Bounds 'hits' replayed from a saved session: the hits are the selection the browser restores (restoreHubOnly:
 * a 3.2 file keeps hub-only refs in featureHub.selectedFeatures and leaves them out of the top-level list; a 3.1.0
 * file has only featureHub.selected). The sessions here are real exports (collectFrontendState). They are written to
 * tests/fixtures/window_quant/hub_selection.json (FIBERBROWSER_WRITE_QUANT_GOLDEN=1), and the headless twin
 * (services/window_quant.py saved_selection + selection_hits) is held to the same spans by tests/test_window_quant_twin.py.
 */
import '../../lab/testSetup';
import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { normalizeFeatureRefs, type FeatureRef } from '../../stores/featureStore';
import { collectFrontendState } from '../../api/session';
import { EMPTY_HUB, hitSelectionEntry } from '../hub/hubState';
import { restoreHubOnly } from '../hub/migration';
import { forgetEntries } from '../hub/selectionModel';
import { setHubSelection } from '../hub/hubSelectionStore';
import type { FeatureHit, FeatureSet } from '../hub/types';
import { selectionHits } from './hits';

const FIX = path.resolve(__dirname, '../../../../../tests/fixtures/window_quant/hub_selection.json');
const initial = useBrowserStore.getState();
const plain = <T,>(v: T): T => JSON.parse(JSON.stringify(v));
beforeEach(() => {
  forgetEntries();
  useBrowserStore.setState({ ...initial, chrom: 'chrT', start: 0, end: 10_000, featureHub: EMPTY_HUB, selectedFeatures: [],
    selectedPeaks: new Set(), peakModes: {}, _historyStack: [], _historyPointer: -1 } as never);
});

function set(setId: string, typeId: string, hits: FeatureHit[], kind: 'browser' | 'scan' = 'browser'): FeatureSet {
  return {
    setId, typeId, type: { typeId, module: typeId.split('.')[0], label: typeId, plural: typeId, provides: ['hit', 'state'] as never, anchor: 'centre', zeroWidth: false, scores: [] },
    frame: { kind: 'linear', chrom: 'chrT' }, datasets: ['dsA', 'dsB'], groups: [], coverage: { territory: 'view' }, status: 'complete',
    provenance: { producer: kind === 'scan' ? 'scan' : 'browser', module: 't', inputs: [], units: 'view' },
    source: kind === 'scan' ? { kind: 'scan', scanId: 's1' } as never : { kind: 'inline', hits },
  } as FeatureSet;
}
const hit = (setId: string, hitId: string, typeId: string, start: number, extra: Partial<FeatureHit> = {}): FeatureHit =>
  ({ setId, hitId, typeId, frame: { kind: 'linear', chrom: 'chrT' }, chrom: 'chrT', start, end: start + 40, anchor: start + 20, label: hitId.split(':').pop(), scores: {}, ...extra }) as FeatureHit;
const fpRef = (ds: string): FeatureRef => ({ kind: 'fp-class', source: 'job1', id: 'fam3', datasetId: ds, chrom: 'chrT', start: 2000, end: 2040, label: 'fam3' });
const fpSet = set('browser:fp-class:job1', 'fp.class', [hit('browser:fp-class:job1', 'fp-class:job1:fam3', 'fp.class', 2000, { legacyRefs: [fpRef('dsA'), fpRef('dsB')] })]);
const peakSet = set('browser:peaks:r1', 'peaks.peak', [hit('browser:peaks:r1', 'peak:r1:4000', 'peaks.peak', 4000, { stateSpec: { kind: 'open' } })]);
const scanHit = hit('hub:abc:fp', 'h1', 'fp.tfsite', 7000);
const scanSet = set('hub:abc:fp', 'fp.tfsite', [scanHit], 'scan');
const entryOf = (s: FeatureSet) => hitSelectionEntry(s, s === scanSet ? scanHit : (s.source as { hits: FeatureHit[] }).hits[0]);

/** The selection keys a saved frontend state carries (all the replay reads). */
const selectionKeys = (fe: Record<string, any>) => ({ ...('selectedFeatures' in fe ? { selectedFeatures: fe.selectedFeatures } : {}),
  featureHub: { selected: fe.featureHub?.selected ?? [], ...(fe.featureHub && 'selectedFeatures' in fe.featureHub ? { selectedFeatures: fe.featureHub.selectedFeatures } : {}) } });
/** The hits the Quantify card computes over after the browser restores this state. */
const restoredSpans = (fe: Record<string, unknown>) => {
  const out = restoreHubOnly(plain(fe));
  return selectionHits(normalizeFeatureRefs(out.selectedFeatures)).hits.map(h => [h.chrom, h.from, h.to]);
};

describe('a saved selection replays as the hits the browser restores', () => {
  it('3.2 exports, 3.1.0 hub-only selections and 3.0 top-level lists (the headless fixture)', () => {
    setHubSelection([entryOf(fpSet), entryOf(peakSet), entryOf(scanSet)]);
    const native = selectionKeys(plain(collectFrontendState()) as Record<string, any>);
    // The 3.2 export: hub-only hits (the peak, the scan hit) are in featureHub.selectedFeatures only.
    expect((native.selectedFeatures as FeatureRef[]).map(r => r.kind)).toEqual(['fp-class', 'fp-class']);
    expect(native.featureHub.selectedFeatures).toHaveLength(4);
    const oldHub = { selectedFeatures: [], featureHub: { selected: plain([entryOf(scanSet), entryOf(fpSet)]) } };
    const oldTop = { selectedFeatures: [fpRef('dsA')] };
    // A 3.1.x file with both lists and no featureHub.selectedFeatures: the top-level list wins (convertSavedSelection).
    const both31 = { selectedFeatures: [fpRef('dsA')], featureHub: { selected: plain([entryOf(scanSet)]) } };
    const cases = [{ name: 'native_32_export', frontend: native }, { name: 'hub_only_310', frontend: oldHub }, { name: 'top_level_30', frontend: oldTop },
      { name: 'both_lists_31x', frontend: both31 }]
      .map(c => ({ ...c, spans: restoredSpans(c.frontend) }));
    expect(cases[0].spans).toEqual([['chrT', 2000, 2040], ['chrT', 4000, 4040], ['chrT', 7000, 7040]]);
    expect(cases[1].spans).toEqual([['chrT', 7000, 7040], ['chrT', 2000, 2040]]);
    const out = { _about: 'Saved selections and the hit spans bounds hits uses after the browser restores them (hubSelectionTwin.test.ts writes it).', cases };
    if (process.env.FIBERBROWSER_WRITE_QUANT_GOLDEN) { fs.writeFileSync(FIX, `${JSON.stringify(out, null, 1)}\n`); return; }
    expect(JSON.parse(fs.readFileSync(FIX, 'utf8'))).toEqual(out);
  });
});
