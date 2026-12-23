/** 3.1.4 merge Codex round (audit63 r314merge) #4, #10: each test failed before its fix. */
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { clusterMergeInputs, chartRoundStillCurrent } from '../../components/controls/cluster-detail/clusterChartScope';
import { formatClusterAssignmentsForState } from '../../utils/dataExportActions';
import { REFILL_MERGE_REFUSAL, fitAssignments } from './clusterRefill';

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

describe('#6 #7 #8 the reads the panels show: scans refuse, State rules and exports keep to them', () => {
  const st = (over: Record<string, unknown> = {}): any => ({
    chrom: 'chr1', start: 1000, end: 5000,
    panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A', subTracks: [] },
      { id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B', subTracks: [] }],
    datasets: [{ id: 'A', label: 'A' }, { id: 'B', label: 'B' }],
    filteredReadIds: { A: new Set(['a', 'b']) }, clusterAssignments: {}, clusterFocus: {}, jupyterReadFilter: {},
    clusterTreeNodes: {}, activeClusterTreeNodeId: null, ...over,
  });
  it('#6 a scan is refused for a dataset with Keep only or a hidden read, not for an unrestricted one', async () => {
    const { scanConstrainedDatasets } = await import('../hub/ScanDialog');
    expect(scanConstrainedDatasets(st(), {}, ['A', 'B'])).toEqual(['A']);
    expect(scanConstrainedDatasets(st({ filteredReadIds: {} }), { B: new Set(['x']) }, ['A', 'B'])).toEqual(['B']);
    expect(scanConstrainedDatasets(st({ filteredReadIds: {} }), {}, ['A', 'B'])).toEqual([]);
    // A Keep-only copy next to an unrestricted panel of the same dataset: the panels show every read between them.
    const two = st({ panels: [...st().panels, { id: 'pA2', contentType: 'dataset', datasetId: 'A', stateKey: 'A:copy', subTracks: [] }],
      filteredReadIds: { 'A:copy': new Set(['a']) } });
    expect(scanConstrainedDatasets(two, {}, ['A'])).toEqual([]);
  });
  it('#7 State rules send the panels\' restricted reads per dataset', async () => {
    const { restrictedReadsByDataset } = await import('../hub/selectionParity');
    expect(restrictedReadsByDataset(st())).toEqual({ A: ['a', 'b'] });
    expect(restrictedReadsByDataset(st(), ['B'])).toEqual({});
  });
  it('#8 the working-set and footprint exports keep each panel\'s shown reads', async () => {
    const { shownInView } = await import('../../utils/dataExportActions');
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['b']), B: new Set(['y']) } } as never);
    const view = { chrom: 'chr1', start: 1000, end: 5000, genomeKey: 'test', panelIds: ['pA', 'pB'] } as never;
    const reads = (ids: string[]) => ({ reads: ids.map(id => ({ id })) });
    const out = shownInView(st(), view, { A: reads(['a', 'b', 'c']), B: reads(['x', 'y']) });
    expect(out.A.reads!.map(r => r.id)).toEqual(['a']);
    expect(out.B.reads!.map(r => r.id)).toEqual(['x']);
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
  });
});

describe('#3 #11 refill labels stay the refill\'s', () => {
  const fit = { a: 0, b: 1, c: 2 };
  const refilled = { a: 0, b: 1, c: 2, n: 0, u: -1 };
  const live = (over: Record<string, unknown> = {}) => {
    useBrowserStore.setState({
      chrom: 'chr1', start: 1000, end: 5000,
      panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', subTracks: [], collapsed: false, linkGroup: null }] as never,
      clusterAssignments: { A: refilled }, clusterOrder: { A: [0, 1, 2] }, clusterLabelSpace: { A: 'fit:1' },
      clusterFocus: { A: new Set([0, 1]) }, selectedClusters: {},
      clusterRefillInfo: { A: { requestKey: 'k', base: fit, written: refilled, added: 2, total: 5, counts: {}, labelSpace: 'fit:1' } },
      ...over,
    } as never);
  };
  it('#3 dynamic reassignment leaves a panel the refill owns (at request and when its answer comes)', async () => {
    const { withoutRefilledPanels, refillOwnsPanel } = await import('./useClusterRefill');
    live();
    const s = useBrowserStore.getState();
    expect(refillOwnsPanel(s, 'A')).toBe(true);
    expect(withoutRefilledPanels({ A: ['A'] }, s)).toEqual({});
    // Refill restored (no live pass, nothing to refill): dynamic reassignment as before.
    live({ clusterAssignments: { A: fit }, clusterRefillInfo: {}, clusterFocus: {} });
    expect(withoutRefilledPanels({ A: ['A'] }, useBrowserStore.getState())).toEqual({ A: ['A'] });
  });
  it('#11 group reads then Clear gives back the fit, not the refill\'s labels', async () => {
    const { applyReadGroups, restoreReadGroups } = await import('../../utils/readGroups');
    live();
    const applied = applyReadGroups({ byDataset: { A: { a: 0, b: 1, c: 1, n: 1 } }, order: [0, 1], labels: {}, patterns: {}, regions: [] } as never,
      { A: ['A'] }, 'Group reads');
    restoreReadGroups(applied);
    const s = useBrowserStore.getState();
    expect(s.clusterAssignments.A).toEqual(fit);
    expect(s.clusterLabelSpace.A).toBe('fit:1');
  });
  it('#11 duplicating a panel moves its refill pass with its labels', () => {
    live();
    useBrowserStore.getState().duplicatePanel('pA');
    const s = useBrowserStore.getState();
    const info = s.clusterRefillInfo.pA;
    expect(info?.written).toBe(s.clusterAssignments.pA);
    expect(fitAssignments(s.clusterAssignments, s.clusterRefillInfo).pA).toEqual(fit);
  });
});

describe('#8 #9 a DAF panel\'s strand', () => {
  it('#8 the exports ask once per strand; a dataset with an unstranded panel once for every read', async () => {
    const { viewStrandRequests } = await import('../../utils/dataExportActions');
    const s = { panels: [
      { id: 'ct', contentType: 'dataset', datasetId: 'D', stateKey: 'ct', strand: 'CT', subTracks: [] },
      { id: 'ga', contentType: 'dataset', datasetId: 'D', stateKey: 'ga', strand: 'GA', subTracks: [] },
      { id: 'e', contentType: 'dataset', datasetId: 'E', stateKey: 'E', subTracks: [] },
      { id: 'e2', contentType: 'dataset', datasetId: 'E', stateKey: 'e2', strand: 'CT', subTracks: [] },
    ] } as never;
    const view = { chrom: 'chr1', start: 0, end: 10, genomeKey: 'g', panelIds: ['ct', 'ga', 'e', 'e2'] } as never;
    const got = viewStrandRequests(s, view).map(r => [r.strand, r.datasetIds, (r.view as { panelIds: string[] }).panelIds]);
    expect(got).toEqual([['CT', ['D'], ['ct']], ['GA', ['D'], ['ga']], [null, ['E'], ['e', 'e2']]]);
  });
  it('#9 zoomed-out coverage sends the panel\'s strand', async () => {
    const shared = await import('../../api/sharedFetch');
    const calls: string[] = [];
    const spy = (await import('vitest')).vi.spyOn(shared, 'fetchJsonSharedGet').mockImplementation(async (key: string) => { calls.push(key); return { coverage: [], max: 0 } as never; });
    const { getCoverage } = await import('../../api/coverage');
    await getCoverage('chr1', 0, 10, 10, 'D', undefined, false, undefined, false, true, { strand: 'GA' });
    expect(calls[0]).toContain('strand=GA');
    spy.mockRestore();
  });
});
