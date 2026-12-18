/** 3.1.4 merge Codex round (audit63 r314merge) #4, #10: each test failed before its fix. */
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { clusterMergeInputs, chartRoundStillCurrent } from '../../components/controls/cluster-detail/clusterChartScope';
import { formatClusterAssignmentsForState } from '../../utils/dataExportActions';
import { REFILL_MERGE_REFUSAL } from './clusterRefill';

const base = { a: 0, b: 1, c: 2 };
const written = { a: 0, b: 1, c: 2, n: 0 };

function live(over: Record<string, unknown> = {}): any {
  return {
    chrom: 'chr1', start: 1000, end: 5000, currentGenome: 'test',
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A', subTracks: [] }],
    datasets: [{ id: 'A', label: 'A' }],
    clusterAssignments: { A: written }, clusterRefillInfo: { A: { requestKey: 'k', base, written, added: 1, total: 4, counts: {} } },
    clusterLabelSpace: { A: 'fit:1' }, clusterOrder: { A: [0, 1, 2] }, clusterFocus: { A: new Set([0, 1]) },
    selectedClusters: {}, clusterPeakRegions: [{ start: 2000, end: 2020, mode: 'accessibility' }], clusterWindowPeaks: null,
    selectedPeaks: new Set(), peakModes: {}, getAllPeaks: () => [], clusterPatterns: {}, readSortOrder: {},
    activeReadIds: {}, ...over,
  };
}

describe('#4 Merge similar clusters and Delete are refused while a refill holds the labels', () => {
  it('sends nothing and says why; an answer is not applied once a refill holds them', () => {
    const s = live();
    const inputs = clusterMergeInputs(s, ['A'], { A: 'A' });
    expect(inputs.refused).toBe(REFILL_MERGE_REFUSAL);
    expect(inputs.rounds).toEqual([]);
    // The fit's own labels (no live refill): sent as before.
    const fit = live({ clusterAssignments: { A: base }, clusterRefillInfo: {} });
    const ok = clusterMergeInputs(fit, ['A'], { A: 'A' });
    expect(ok.refused).toBeNull();
    expect(ok.rounds).toHaveLength(1);
    // A round sent from the fit, with a refill pass written meanwhile: not current.
    expect(chartRoundStillCurrent(ok.rounds[0], ok.view, s)).toBe(false);
  });
});

describe('3.1.5 integration audit #1: a refill on another panel does not drop a merge answer', () => {
  it('an answer for panel A stays current when a refill pass lands on panel B meanwhile', () => {
    const two = (over: Record<string, unknown>) => live({
      panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A', subTracks: [] },
        { id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B', subTracks: [] }],
      datasets: [{ id: 'A', label: 'A' }, { id: 'B', label: 'B' }],
      clusterLabelSpace: { A: 'fit:1', B: 'fit:2' }, ...over,
    });
    const bBase = { x: 0, y: 1 };
    const bWritten = { x: 0, y: 1, z: 0 };
    const before = two({ clusterAssignments: { A: base, B: bBase }, clusterRefillInfo: {} });
    const sent = clusterMergeInputs(before, ['A'], { A: 'A' });
    expect(sent.refused).toBeNull();
    expect(sent.rounds).toHaveLength(1);
    const after = two({ clusterAssignments: { A: base, B: bWritten },
      clusterRefillInfo: { B: { requestKey: 'kB', base: bBase, written: bWritten, added: 1, total: 3, counts: {} } } });
    expect(chartRoundStillCurrent(sent.rounds[0], sent.view, after)).toBe(true);
  });
});

describe('#10 the cluster TSV and a saved clustering keep the fit, not the refill pass', () => {
  beforeEach(() => {
    useBrowserStore.setState({ savedClusters: [] } as never);
  });
  it('the refill-only read is not exported or saved', () => {
    useBrowserStore.setState(live() as never);
    const tsv = formatClusterAssignmentsForState(useBrowserStore.getState());
    const rows = tsv.split('\n').filter(l => l && !l.startsWith('#') && !l.startsWith('read_id'));
    expect(rows.map(r => r.split('\t')[0]).sort()).toEqual(['a', 'b', 'c']);
    useBrowserStore.getState().saveCurrentClustering('x');
    const saved = useBrowserStore.getState().savedClusters.at(-1)!;
    expect(Object.keys(saved.panelResults?.[0]?.assignments ?? {}).sort()).toEqual(['a', 'b', 'c']);
    expect(Object.keys((saved as any).assignments.A).sort()).toEqual(['a', 'b', 'c']);
  });
});
