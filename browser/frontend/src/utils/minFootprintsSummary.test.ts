import { describe, expect, it } from 'vitest';
import {
  countsViewKey, hiddenBadgeText, minFootprintsLabel, summarizeMinFootprintsHidden,
} from './minFootprintsSummary';
import { applyImportedState, collectFrontendState } from '../api/session';
import { useBrowserStore } from '../stores/browserStore';
import { deserializeSavedState, serializeState } from '../stores/historySlice';
import { DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS, normalizeMinFootprintsRelaxed } from '../stores/uiSlice';
import { hiddenSnapshot, paritySnapshot } from '../hooks/jupyterParityBridge';
import figureDefaults from '../../../data/figure_defaults.json';

const c = (kept: number, uncalled: number, fewer: number) => ({
  total: kept + 7, kept, hidden: 7, background: 0, detectable: 0, unclassified: 0, unscored: 0, unknown: kept, structure_scored: 0,
  uncalled_hidden: uncalled, min_footprints_hidden: fewer,
} as any);

describe('the hidden-read count over the read panels', () => {
  it('adds uncalled and fewer-than-threshold reads, over the reads the filter applies to (signal-kept)', () => {
    const s = summarizeMinFootprintsHidden({ a: { datasetId: 'a', locus: 'chr1|0|10|a|||', counts: c(3202, 3, 26) } })!;
    expect(s).toEqual({ reads: 3202, hidden: 29, uncalled: 3, fewer: 26, datasets: 1 });
    expect(hiddenBadgeText(s)).toBe('29 of 3,202 hidden');
  });

  it('counts each dataset view once (split, strand and haplotype panels), and every dataset and locus', () => {
    expect(countsViewKey({ datasetId: 'a', locus: 'chr1|0|10|a|||+' })).toBe(countsViewKey({ datasetId: 'a', locus: 'chr1|0|10|a|||-|hap:1' }));
    expect(countsViewKey({ datasetId: 'a', locus: 'chr1|0|10|a|s2|chr2:5-9|' })).not.toBe(countsViewKey({ datasetId: 'a', locus: 'chr1|0|10|a|||' }));
    const s = summarizeMinFootprintsHidden({
      a: { datasetId: 'a', locus: 'chr1|0|10|a|||', counts: c(100, 1, 4) },
      'a:split': { datasetId: 'a', locus: 'chr1|0|10|a|||+', counts: c(100, 1, 4) },
      b: { datasetId: 'b', locus: 'chr1|0|10|b|||', counts: c(50, 0, 50) },
      linked: { datasetId: 'a', locus: 'chr1|0|10|a|s2|chr2:5-9|', counts: c(10, 0, 1) },
    })!;
    expect(s).toEqual({ reads: 160, hidden: 56, uncalled: 1, fewer: 55, datasets: 3 });
  });

  it('is null with no counts (BigBed data, still loading), and "none hidden" at zero', () => {
    expect(summarizeMinFootprintsHidden({})).toBeNull();
    expect(summarizeMinFootprintsHidden({ a: null })).toBeNull();
    expect(hiddenBadgeText(null)).toBeNull();
    expect(hiddenBadgeText({ reads: 5, hidden: 0, uncalled: 0, fewer: 0, datasets: 1 })).toBe('none hidden');
  });

  it('All reads, including uncalled: the server hides nothing, so nothing is counted', () => {
    const s = summarizeMinFootprintsHidden({ a: { datasetId: 'a', locus: 'x', counts: c(3202, 0, 0) } })!;
    expect(s.hidden).toBe(0);
  });
});

describe('the control\'s wording', () => {
  it('marks the default, a set threshold, the escape hatch and auto-relax', () => {
    expect(minFootprintsLabel(5, null)).toMatchObject({ value: 'Min footprints 5', note: '(default)', isDefault: true });
    expect(minFootprintsLabel(5, null).sentence).toBe('Reads with fewer than 5 footprint calls, and reads without footprint calls, are hidden.');
    expect(minFootprintsLabel(9, null)).toMatchObject({ value: 'Min footprints 9', note: '', isDefault: false });
    expect(minFootprintsLabel(MIN_FOOTPRINTS_ALL_READS, null)).toMatchObject({ value: 'All reads', allReads: true });
    const relaxed = { from: 5, label: 'Sample A', hidden: 12 };
    expect(minFootprintsLabel(0, relaxed)).toMatchObject({ value: 'Min footprints 0', note: '(auto-relaxed from 5)', relaxed });
    // A record that no longer describes the setting (an undo put 5 back) says nothing.
    expect(minFootprintsLabel(5, relaxed).relaxed).toBeNull();
  });
});

describe('auto-relax and the new fields in sessions and history', () => {
  const session = { datasets: [], overlays: [], has_fasta: false, viewport: { chrom: 'chr1', start: 0, end: 500 } };
  const fresh = () => useBrowserStore.setState({
    minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null, minFootprintsRelaxed: null,
    minFootprintsAutoRelax: true,
  } as any);

  it('relaxing records what it lowered; the record is saved, restored and cleared by any later choice', () => {
    fresh();
    expect(useBrowserStore.getState().relaxDefaultMinFootprints({ datasetId: 'd', label: 'Sample A', hidden: 40 })).toBe(true);
    const saved = collectFrontendState();
    expect(saved.minFootprintsRelaxed).toEqual({ from: 5, label: 'Sample A', hidden: 40 });
    expect(saved.minFootprintsAutoRelax).toBe(true);
    fresh();
    applyImportedState({ ...session, frontend: saved });
    expect(useBrowserStore.getState().minFootprints).toBe(0);
    expect(useBrowserStore.getState().minFootprintsRelaxed).toEqual({ from: 5, label: 'Sample A', hidden: 40 });
    const snap = serializeState(useBrowserStore.getState());
    expect(deserializeSavedState(snap).minFootprintsRelaxed).toEqual({ from: 5, label: 'Sample A', hidden: 40 });
    useBrowserStore.getState().setMinFootprints(2);
    expect(useBrowserStore.getState().minFootprintsRelaxed).toBeNull();
  });

  it('an older session keeps its value, has nothing relaxed and auto-relax on (never the open session\'s)', () => {
    useBrowserStore.setState({ minFootprintsRelaxed: { from: 5, label: 'x', hidden: 1 }, minFootprintsAutoRelax: false } as any);
    applyImportedState({ ...session, frontend: { minFootprints: 0 } });
    const s = useBrowserStore.getState();
    expect(s.minFootprints).toBe(0);
    expect(s.minFootprintsRelaxed).toBeNull();
    expect(s.minFootprintsAutoRelax).toBe(true);
    expect(deserializeSavedState({ ...serializeState(s), minFootprintsRelaxed: undefined, minFootprintsAutoRelax: undefined } as any))
      .toMatchObject({ minFootprintsRelaxed: null, minFootprintsAutoRelax: true });
    expect(normalizeMinFootprintsRelaxed({ from: 'x' })).toBeNull();
  });

  it('auto-relax off is saved with the session', () => {
    fresh();
    useBrowserStore.getState().setMinFootprintsAutoRelax(false);
    const saved = collectFrontendState();
    fresh();
    applyImportedState({ ...session, frontend: saved });
    expect(useBrowserStore.getState().minFootprintsAutoRelax).toBe(false);
    fresh();
  });
});

describe('parity: the notebook reads the same default and counts', () => {
  it('reports the default (5, as the headless figure defaults), auto-relax and the counts', () => {
    expect(DEFAULT_MIN_FOOTPRINTS).toBe(5);
    expect((figureDefaults as any).settings.minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
    useBrowserStore.setState({ minFootprints: 5, minFootprintsRelaxed: null, minFootprintsAutoRelax: true,
      signalCounts: { a: { datasetId: 'a', locus: 'chr1|0|10|a|||', counts: c(100, 2, 8) } } } as any);
    const p = paritySnapshot();
    expect(p.min_footprints).toBe(5);
    expect(p.min_footprints_default).toBe(5);
    expect(p.min_footprints_auto_relax).toBe(true);
    expect(p.min_footprints_relaxed).toBeNull();
    expect(p.reads_hidden_by_min_footprints).toEqual({ reads: 100, hidden: 10, uncalled_hidden: 2, few_footprints_hidden: 8, datasets: 1 });
    useBrowserStore.setState({ signalCounts: {} } as any);
    expect(hiddenSnapshot(useBrowserStore.getState())).toBeNull();
  });
});
