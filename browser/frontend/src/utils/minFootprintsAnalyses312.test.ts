/**
 * Every analysis uses the reads the read track shows (3.1.2): Min footprints' threshold goes with every analysis
 * request (clustering, Plots, footprint sizes, the hub), not only the uncalled-read rule. The server assumes the
 * default (5) when a request doesn't say, so the browser sends the value whenever it is not 5, -1 and 0 included;
 * the display read routes (absent: 0) get it explicitly from the analyses that read through them.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS, autoAllReadsText, minFootprintsNoticeApplies, normalizeMinFootprintsRelaxed } from '../stores/uiSlice';
import { minFootprintsLabel } from './minFootprintsSummary';
import { clusterAllReads, fetchFootprintSizes } from '../api/clustering';
import { fetchEngineReads } from '../features/plots/useProfileData';
import { analysisSettingsKey } from '../hooks/useAnalysisSettingsKey';
import { withMinFootprints } from './signalFilters';
import { autoRelaxDecision } from './minFootprintsAutoRelax';

function stubFetch(body: unknown = {}) {
  const fetchMock = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify(body), {
    status: 200, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}
const urlOf = (call: unknown[]) => new URL(String(call[0]), 'http://localhost');

describe('Min footprints reaches every analysis', () => {
  beforeEach(() => { useBrowserStore.getState().setMinFootprints(DEFAULT_MIN_FOOTPRINTS); });
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); useBrowserStore.getState().setMinFootprints(DEFAULT_MIN_FOOTPRINTS); });

  it('clustering sends the threshold (the reads the view hides are not clustered)', async () => {
    const f = stubFetch({ results: {} });
    useBrowserStore.getState().setMinFootprints(12);
    await clusterAllReads('chr1', 0, 1000, [{ start: 10, end: 20 }], 2, false, ['ds']);
    expect(urlOf(f.mock.calls[0]).searchParams.get('min_footprints')).toBe('12');
    useBrowserStore.getState().setMinFootprints(0);
    await clusterAllReads('chr1', 0, 1000, [{ start: 10, end: 20 }], 2, false, ['ds']);
    expect(urlOf(f.mock.calls[1]).searchParams.get('min_footprints')).toBe('0');
    useBrowserStore.getState().setMinFootprints(MIN_FOOTPRINTS_ALL_READS);
    await clusterAllReads('chr1', 0, 1000, [{ start: 10, end: 20 }], 2, false, ['ds']);
    const all = urlOf(f.mock.calls[2]).searchParams;
    expect([all.get('min_footprints'), all.get('hide_uncalled')]).toEqual(['-1', 'false']);
  });

  it('the default (5) is what the server assumes: requests stay as they were', async () => {
    const f = stubFetch({ results: {} });
    await clusterAllReads('chr1', 0, 1000, [{ start: 10, end: 20 }], 2, false, ['ds']);
    expect(urlOf(f.mock.calls[0]).searchParams.has('min_footprints')).toBe(false);
  });

  it('footprint sizes (size enrichment, V-plot) send it beside their own per-row threshold', async () => {
    const f = stubFetch({ success: true, groups: [] });
    useBrowserStore.getState().setMinFootprints(9);
    await fetchFootprintSizes('chr1', 0, 1000, { sizeBin: 5, posBin: 10, sizeMin: 0, sizeMax: 500, mode: 'size', normalization: 'raw',
      sigmaSizeBp: 0, sigmaPosBp: 0, minFootprints: 20, groupBy: 'all', datasetIds: ['ds'] } as never);
    const q = urlOf(f.mock.calls[0]).searchParams;
    expect(q.get('min_footprints')).toBe('9');
    expect(JSON.parse(String(f.mock.calls[0][1]?.body)).row_min_footprints).toBe(20);   // the plot's own row threshold
  });

  it('Plots reads through the display route with the store value, the default included (absent there means 0)', async () => {
    const f = stubFetch({ reads: [] });
    await fetchEngineReads({ region: { chrom: 'chr1', start: 0, end: 1000, genome: null }, panels: [{ key: 'p', datasetId: 'ds', label: 'ds' }],
      source: 'nuc', readCap: 100, sampleSeed: 's', groupBy: 'none' } as never);
    expect(urlOf(f.mock.calls[0]).searchParams.get('min_footprints')).toBe('5');
    expect(withMinFootprints(new URLSearchParams('min_footprints=2')).get('min_footprints')).toBe('2');
  });

  it('analysis results are keyed by the threshold, so a change refetches', () => {
    const base = analysisSettingsKey(0, true, 90, []);
    expect(analysisSettingsKey(0, true, 90, [], DEFAULT_MIN_FOOTPRINTS)).toBe(base);
    expect(analysisSettingsKey(0, true, 90, [], 0)).not.toBe(base);
    expect(analysisSettingsKey(0, true, 90, [], 8)).not.toBe(analysisSettingsKey(0, true, 90, [], 0));
    expect(analysisSettingsKey(0, true, 90, [], MIN_FOOTPRINTS_ALL_READS)).toBe(analysisSettingsKey(0, true, 90, [], true));
  });

  it('an uncalled file auto-relaxes to All reads (the view and every analysis show them), and says so', () => {
    const st = () => useBrowserStore.getState();
    useBrowserStore.setState({ minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null });
    expect(st().relaxToAllReadsMinFootprints({ datasetId: 'raw', label: 'raw.bam', hidden: 40 })).toBe(true);
    expect(st().minFootprints).toBe(MIN_FOOTPRINTS_ALL_READS);
    expect(autoAllReadsText(st().minFootprintsNotice, st().minFootprints)).toBe('auto: no footprint calls in this file');
    expect(minFootprintsNoticeApplies(st().minFootprintsNotice, 'raw', st().minFootprints)).toBe(true);
    // Leaving All reads goes back to the default and stays there (no second automatic step).
    st().leaveAllReadsMinFootprints();
    expect(st().minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
    expect(st().relaxToAllReadsMinFootprints({ datasetId: 'raw', label: 'raw.bam', hidden: 40 })).toBe(false);
    // From the automatic relax to 0 (short reads, then an uncalled view) it goes on; from a threshold the user set, never.
    useBrowserStore.setState({ minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null });
    st().relaxDefaultMinFootprints({ datasetId: 'amp', label: 'amp.bam', hidden: 20 });
    expect(st().relaxToAllReadsMinFootprints({ datasetId: 'raw', label: 'raw.bam', hidden: 40 })).toBe(true);
    st().setMinFootprints(3);
    expect(st().relaxToAllReadsMinFootprints({ datasetId: 'raw', label: 'raw.bam', hidden: 40 })).toBe(false);
    expect(st().minFootprints).toBe(3);
  });

  it('3.2 toolbar: the auto-relax switch governs both relaxes, and the toolbar labels the automatic All reads', () => {
    const st = () => useBrowserStore.getState();
    const notice = { datasetId: 'raw', label: 'raw.bam', hidden: 40 };
    useBrowserStore.setState({ minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null, minFootprintsRelaxed: null, minFootprintsAutoRelax: false });
    expect(st().relaxDefaultMinFootprints(notice)).toBe(false);
    expect(st().relaxToAllReadsMinFootprints(notice)).toBe(false);
    expect(st().minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
    useBrowserStore.setState({ minFootprintsAutoRelax: true });
    expect(st().relaxToAllReadsMinFootprints(notice)).toBe(true);
    expect(st().minFootprintsRelaxed).toMatchObject({ from: DEFAULT_MIN_FOOTPRINTS, allReads: true });
    const label = minFootprintsLabel(st().minFootprints, st().minFootprintsRelaxed);
    expect(label.allReads).toBe(true);
    expect(label.relaxed?.allReads).toBe(true);
    expect(label.note).toContain('auto: no footprint calls in this file');
    expect(normalizeMinFootprintsRelaxed(JSON.parse(JSON.stringify(st().minFootprintsRelaxed)))).toEqual(st().minFootprintsRelaxed);
    // A choice of the user's ends the record.
    st().leaveAllReadsMinFootprints();
    expect(st().minFootprintsRelaxed).toBeNull();
    expect(minFootprintsLabel(st().minFootprints, st().minFootprintsRelaxed).note).toBe('(default)');
  });

  it('the relax needs every panel with reads in view emptied: a mixed view keeps the threshold', () => {
    const few = (h = 20) => ({ kind: 'few' as const, hidden: h, datasetId: 'amp', label: 'amp' });
    const unc = (h = 40) => ({ kind: 'uncalled' as const, hidden: h, datasetId: 'raw', label: 'raw' });
    expect(autoRelaxDecision([unc()])).toMatchObject({ to: 'all', datasetId: 'raw' });
    expect(autoRelaxDecision([unc(), { kind: 'none' }])).toMatchObject({ to: 'all' });
    // A called dataset shows reads: no relax (its hidden reads stay out of its display and analyses).
    expect(autoRelaxDecision([unc(), { kind: 'shown' }])).toBeNull();
    expect(autoRelaxDecision([few(), { kind: 'shown' }])).toBeNull();
    // Still loading: wait.
    expect(autoRelaxDecision([unc(), { kind: 'pending' }])).toBeNull();
    // Short reads and an uncalled file: to 0 first (the short reads then show, which stops the second step).
    expect(autoRelaxDecision([few(), unc()])).toMatchObject({ to: 'zero', datasetId: 'amp' });
    expect(autoRelaxDecision([few(3)])).toBeNull();
    expect(autoRelaxDecision([{ kind: 'none' }])).toBeNull();
  });

  it('every mounted panel reports on its own: a split panel or a graph panel showing reads keeps the threshold', async () => {
    const { reportPanelReadState, clearPanelReadState, resetPanelReadStates } = await import('./minFootprintsAutoRelax');
    resetPanelReadStates();
    useBrowserStore.setState({ minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null });
    const uncalled = { kind: 'uncalled' as const, hidden: 40, datasetId: 'raw', label: 'raw' };
    reportPanelReadState('ds#x', { kind: 'shown' });   // split side X of the same state key
    reportPanelReadState('ds#y', uncalled);            // side Y
    reportPanelReadState('graph:g1', { kind: 'shown' });
    await Promise.resolve();
    expect(useBrowserStore.getState().minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
    clearPanelReadState('ds#x');
    await Promise.resolve();
    expect(useBrowserStore.getState().minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);   // the graph panel still shows reads
    clearPanelReadState('graph:g1');
    await Promise.resolve();
    expect(useBrowserStore.getState().minFootprints).toBe(MIN_FOOTPRINTS_ALL_READS);
    resetPanelReadStates();
  });

  it('a fresh Quantify sample never counts a read hidden in a panel of its dataset', async () => {
    const { hiddenReadIds } = await import('../features/windowQuant/readBasis');
    const { useReadActionsStore } = await import('../stores/readActionsStore');
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r1', 'r2']), B: new Set(['r2']) } } as never);
    expect([...hiddenReadIds(['A', 'B'])].sort()).toEqual(['r1', 'r2']);
    expect([...hiddenReadIds(['A'])].sort()).toEqual(['r1', 'r2']);
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
  });
});
