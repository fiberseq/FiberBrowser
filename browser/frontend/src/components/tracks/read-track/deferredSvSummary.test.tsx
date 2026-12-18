/** A large named load (a cluster refill's visible clusters) draws its reads first; its SV band follows from the same
 * request (sv_summary_only), and a newer load abandons it (services/read_endpoint.py defer_sv_summary). */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const getCompactReads = vi.fn();
const getDeferredSvSummary = vi.fn();
const registerReadSet = vi.fn();
vi.mock('../../../api/readSets', async importOriginal => ({
  ...(await importOriginal<typeof import('../../../api/readSets')>()),
  registerReadSet: (...args: unknown[]) => registerReadSet(...args),
}));
vi.mock('../../../api/readOperations', async importOriginal => ({
  ...(await importOriginal<typeof import('../../../api/readOperations')>()),
  getCompactReads: (...args: unknown[]) => getCompactReads(...args),
  getCompactReadsAll: (...args: unknown[]) => getCompactReads(...args),
  getDeferredSvSummary: (...args: unknown[]) => getDeferredSvSummary(...args),
}));

import { useReadTrackData } from './useReadTrackData';
import { useBrowserStore } from '../../../stores/browserStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

type Params = Parameters<typeof useReadTrackData>[0];
const params = (overrides: Partial<Params> = {}): Params => ({
  readStrand: null, chrom: 'chr1', start: 1000, end: 3000, datasetId: 'ds', spanningOnly: false,
  width: 800, height: 300, isBAM: true, stateKey: 'ds',
  needsMethylation: false, needsLayers: false, requestedLayers: [], needsLayerQualities: false,
  useServerMetaprofile: false, serverMetaprofileLayers: [],
  needsCigar: false, fillSmallGaps: false, fillGapSize: 0, hideTerminalGaps: true, terminalGapThreshold: 500,
  minFpQuality: 0, minFootprints: 0, showDuplicateReads: false, downsampleCount: null,
  readDisplayMode: 'fit', allReadsDisplayCap: 5000, backgroundReadCap: null, readRowHeight: 3,
  readSeparatorMode: 'off', readSeparatorMinHeight: 3, readSeparatorWidth: 1,
  exportMatchedReadCount: null, exportMatchedReadFetchCount: null,
  legacyLayerInference: true, legacyNucMinSize: 90,
  hasPushedReads: false, jupyterPushedReads: null,
  hasClusterFocus: false, myClusterFocus: null, hasFilter: false, myFilteredReadIds: null,
  myClusterAssignments: {}, myClusterOrder: [], myReadSortOrder: [], hasCluster: false,
  myJupyterOrder: [], hasJupyterFilter: false, jupyterFilterSet: null,
  ...overrides,
} as Params);

let latest: ReturnType<typeof useReadTrackData> | null = null;
function Probe({ p }: { p: Params }) {
  latest = useReadTrackData(p);
  return null;
}

const reads = (deferred: boolean) => ({ count: 1, total: 1, total_in_scope: 1, total_overlapping: 1, width: 2000,
  reads: [{ id: 'a', intervals: [[0, 100, 100]] }], dataset_id: 'ds',
  ...(deferred ? { sv_summary_deferred: true, sv_summary_key: 'k1' } : { sv_summary: { clusters: [] } }) });
const summary = { clusters: [{ id: 'del1', support: 3, informative: 5 }] };

describe('deferred SV summary of a large named load', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    getCompactReads.mockReset();
    getDeferredSvSummary.mockReset();
    registerReadSet.mockReset();
    latest = null;
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it('asks a named load to defer, then shows the follow-up summary of the same request', async () => {
    getCompactReads.mockResolvedValue(reads(true));
    getDeferredSvSummary.mockResolvedValue({ summary, stale: false });
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: new Set(['a', 'b']) })} />); });
    const sent = getCompactReads.mock.calls.at(-1)![0] as URLSearchParams;
    expect(sent.get('defer_sv_summary')).toBe('true');
    expect(getDeferredSvSummary).toHaveBeenCalledTimes(1);
    expect((getDeferredSvSummary.mock.calls[0][0] as URLSearchParams).toString()).toBe(sent.toString());
    expect(getDeferredSvSummary.mock.calls[0][1]).toBe('k1');
    expect(latest?.svSummary).toEqual(summary);
    expect(latest?.svSummaryPending).toBe(false);
  });

  it('an unnamed load never defers and never follows up', async () => {
    getCompactReads.mockResolvedValue(reads(false));
    await act(async () => { root.render(<Probe p={params()} />); });
    const sent = getCompactReads.mock.calls.at(-1)![0] as URLSearchParams;
    expect(sent.has('defer_sv_summary')).toBe(false);
    expect(getDeferredSvSummary).not.toHaveBeenCalled();
  });

  it('a newer load (hide/show) aborts the follow-up; its late answer is never shown', async () => {
    getCompactReads.mockResolvedValue(reads(true));
    let finish: (value: unknown) => void = () => {};
    getDeferredSvSummary.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: new Set(['a', 'b']) })} />); });
    const signal = getDeferredSvSummary.mock.calls[0][2] as AbortSignal;
    expect(signal.aborted).toBe(false);
    getDeferredSvSummary.mockResolvedValue({ summary: { clusters: [] }, stale: false });
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: new Set(['a']) })} />); });
    expect(signal.aborted).toBe(true);
    await act(async () => { finish({ summary, stale: false }); });
    expect(latest?.svSummary).not.toEqual(summary);
  });

  it('a re-run of the read effect for the same request (the band going changes the height) keeps the follow-up', async () => {
    getCompactReads.mockResolvedValue(reads(true));
    let finish: (value: unknown) => void = () => {};
    getDeferredSvSummary.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const ids = new Set(['a', 'b']);
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: ids })} />); });
    expect(latest?.svSummaryPending).toBe(true);
    const signal = getDeferredSvSummary.mock.calls[0][2] as AbortSignal;
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: ids, height: 280 })} />); });
    expect(signal.aborted).toBe(false);
    expect(getDeferredSvSummary).toHaveBeenCalledTimes(1);
    await act(async () => { finish({ summary, stale: false }); });
    expect(latest?.svSummary).toEqual(summary);
    expect(latest?.svSummaryPending).toBe(false);
  });

  it('a stale answer (filters changed in another window) reloads the view instead of showing other reads\' calls', async () => {
    getCompactReads.mockResolvedValue(reads(true));
    let n = 0;   // (bounded: a reload loop fails here instead of hanging)
    getDeferredSvSummary.mockImplementation(async () => { n += 1; if (n > 5) throw new Error('loop'); return { summary: null, stale: true }; });
    const before = useBrowserStore.getState().refreshGeneration;
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: new Set(['a', 'b']) })} />); });
    // One reload; the same request stale again says so instead of reloading in a loop.
    expect(useBrowserStore.getState().refreshGeneration).toBe(before + 1);
    expect(getDeferredSvSummary).toHaveBeenCalledTimes(2);
    expect(latest?.svSummary).toBeNull();
    expect(latest?.warning).toMatch(/out of date/);
  });

  it('a read set the server dropped is registered again once for the follow-up', async () => {
    const many = new Set(Array.from({ length: 1500 }, (_, i) => `m84021_250101_000000_s1/123456789/ccs/fwd/${i}`));
    registerReadSet.mockResolvedValueOnce('set1').mockResolvedValueOnce('set2');
    getCompactReads.mockResolvedValue(reads(true));
    getDeferredSvSummary.mockRejectedValueOnce(new Error('HTTP 410')).mockResolvedValueOnce({ summary, stale: false });
    await act(async () => { root.render(<Probe p={params({ hasFilter: true, myFilteredReadIds: many })} />); });
    expect((getCompactReads.mock.calls.at(-1)![0] as URLSearchParams).get('filter_set')).toBe('set1');
    expect(getDeferredSvSummary).toHaveBeenCalledTimes(2);
    expect((getDeferredSvSummary.mock.calls[1][0] as URLSearchParams).get('filter_set')).toBe('set2');
    expect(registerReadSet.mock.calls[1][2]).toBe(true);
    expect(latest?.svSummary).toEqual(summary);
  });
});
