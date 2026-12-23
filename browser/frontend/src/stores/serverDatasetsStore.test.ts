import { beforeEach, describe, expect, it, vi } from 'vitest';
import { shouldAdoptServerDatasets, useServerDatasetsStore } from './serverDatasetsStore';
import { useBrowserStore } from './browserStore';

const datasetsMock = vi.hoisted(() => ({
  getDatasets: vi.fn(async () => ({ datasets: [{ id: 'late', label: 'Late', paths: ['/x.bam'], data_type: 'bam' }] })),
}));
const statusMock = vi.hoisted(() => ({ getStatus: vi.fn(async () => ({})) }));
vi.mock('../api/datasets', () => ({ getDatasets: datasetsMock.getDatasets }));
vi.mock('../api/status', () => ({ getStatus: statusMock.getStatus }));

describe('server datasets key', () => {
  beforeEach(async () => {
    const { resetStartupAutoJumpForTests } = await import('../utils/startupDatasets');
    resetStartupAutoJumpForTests();
    useServerDatasetsStore.setState({ key: null, steady: 0 });
    datasetsMock.getDatasets.mockReset().mockResolvedValue({
      datasets: [{ id: 'late', label: 'Late', paths: ['/x.bam'], data_type: 'bam' }],
    });
    statusMock.getStatus.mockReset().mockResolvedValue({});
  });

  it('counts heartbeats that report the same key', () => {
    const { setKey } = useServerDatasetsStore.getState();
    setKey('a'); setKey('a');
    expect(useServerDatasetsStore.getState()).toMatchObject({ key: 'a', steady: 2 });
    setKey('b');
    expect(useServerDatasetsStore.getState()).toMatchObject({ key: 'b', steady: 1 });
    setKey(undefined);
    expect(useServerDatasetsStore.getState()).toMatchObject({ key: 'b', steady: 1 });
  });

  it('an empty page takes the server datasets only once their key held and nothing is under way', () => {
    expect(shouldAdoptServerDatasets({ pageDatasets: 0, busy: false, steady: 2 })).toBe(true);
    expect(shouldAdoptServerDatasets({ pageDatasets: 0, busy: false, steady: 1 })).toBe(false);
    expect(shouldAdoptServerDatasets({ pageDatasets: 0, busy: true, steady: 3 })).toBe(false);
    expect(shouldAdoptServerDatasets({ pageDatasets: 1, busy: false, steady: 3 })).toBe(false);
  });

  it('adopts into an empty page, updates viewport BEFORE mounting datasets, and never lists a dataset twice', async () => {
    const { adoptServerDatasetsIfEmpty } = await import('../utils/adoptServerDatasets');
    const { useLaunchUiStore } = await import('../utils/launchSession');
    statusMock.getStatus.mockResolvedValue({
      initial_position: { chrom: 'chr19', start: 47_515_000, end: 47_517_000, gene_name: '' },
    });
    useLaunchUiStore.setState({ deciding: false, restoring: false });
    useBrowserStore.setState({ datasets: [], chrom: 'chr2L', start: 1_000_000, end: 1_020_000 } as never);
    useServerDatasetsStore.setState({ key: 'k', steady: 2 });

    const transitions: string[] = [];
    const unsub = useBrowserStore.subscribe((st, prev) => {
      if (st.chrom !== prev.chrom) transitions.push(`viewport:${st.chrom}`);
      if (st.datasets.length !== prev.datasets.length) transitions.push(`datasets:${st.datasets.length}`);
    });
    try {
      expect(await adoptServerDatasetsIfEmpty()).toBe(true);
    } finally {
      unsub();
    }
    expect(transitions).toEqual(['viewport:chr19', 'datasets:1']);
    expect(useBrowserStore.getState().datasets.map(d => d.id)).toEqual(['late']);
    expect(statusMock.getStatus).toHaveBeenCalledWith(true, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(useBrowserStore.getState()).toMatchObject({ chrom: 'chr19', start: 47_515_000, end: 47_517_000 });
    useBrowserStore.getState().addDataset({ id: 'late', label: 'Late again', paths: ['/x.bam'], data_type: 'bam' } as never);
    expect(useBrowserStore.getState().datasets.map(d => d.label)).toEqual(['Late again']);
    expect(await adoptServerDatasetsIfEmpty()).toBe(false);   // not empty any more
  });

  it('waits while startup hydration is in flight instead of stealing datasets onto the default empty locus', async () => {
    const { adoptServerDatasetsIfEmpty } = await import('../utils/adoptServerDatasets');
    const { beginStartupHydration, endStartupHydration } = await import('../utils/startupDatasets');
    const { useLaunchUiStore } = await import('../utils/launchSession');
    useLaunchUiStore.setState({ deciding: false, restoring: false });
    useBrowserStore.setState({ datasets: [], chrom: 'chr2L', start: 1_000_000, end: 1_020_000 } as never);
    useServerDatasetsStore.setState({ key: 'k', steady: 3 });

    beginStartupHydration();
    try {
      expect(await adoptServerDatasetsIfEmpty()).toBe(false);
      expect(useBrowserStore.getState().datasets).toEqual([]);
    } finally {
      endStartupHydration();
    }

    expect(await adoptServerDatasetsIfEmpty()).toBe(true);
    expect(useBrowserStore.getState().datasets.map(d => d.id)).toEqual(['late']);
  });

  it('does not clobber user navigation during getDatasets() or getStatus(), nor explicit URL coordinates', async () => {
    const { adoptServerDatasetsIfEmpty } = await import('../utils/adoptServerDatasets');
    const { markUrlChoseViewport } = await import('../utils/startupDatasets');
    const { useLaunchUiStore } = await import('../utils/launchSession');
    useLaunchUiStore.setState({ deciding: false, restoring: false });

    // Case 1: User navigates while getDatasets() is in flight -> adoption keeps user's locus.
    let resolveDatasets!: (v: { datasets: unknown[] }) => void;
    datasetsMock.getDatasets.mockImplementationOnce(() => new Promise(res => { resolveDatasets = res; }));
    statusMock.getStatus.mockResolvedValue({
      initial_position: { chrom: 'chr19', start: 47_515_000, end: 47_517_000, gene_name: '' },
    });
    useBrowserStore.setState({ datasets: [], chrom: 'chr2L', start: 1_000_000, end: 1_020_000 } as never);
    useServerDatasetsStore.setState({ key: 'k1', steady: 2 });
    const p1 = adoptServerDatasetsIfEmpty();
    useBrowserStore.getState().setViewport('chr3R', 50_000, 60_000);
    resolveDatasets({ datasets: [{ id: 'late', label: 'Late', paths: ['/x.bam'], data_type: 'bam' }] });
    expect(await p1).toBe(true);
    expect(useBrowserStore.getState()).toMatchObject({ chrom: 'chr3R', start: 50_000, end: 60_000 });
    expect(statusMock.getStatus).not.toHaveBeenCalled();

    // Case 2: User navigates while getStatus() is in flight -> adoption keeps user's locus.
    let resolveStatus!: (v: unknown) => void;
    statusMock.getStatus.mockImplementationOnce(() => new Promise(res => { resolveStatus = res; }));
    useBrowserStore.setState({ datasets: [], chrom: 'chr2L', start: 1_000_000, end: 1_020_000 } as never);
    useServerDatasetsStore.setState({ key: 'k2', steady: 2 });
    const p2 = adoptServerDatasetsIfEmpty();
    await vi.waitFor(() => expect(statusMock.getStatus).toHaveBeenCalledTimes(1));
    useBrowserStore.getState().setViewport('chr2R', 70_000, 80_000);
    resolveStatus({ initial_position: { chrom: 'chr19', start: 47_515_000, end: 47_517_000, gene_name: '' } });
    expect(await p2).toBe(true);
    expect(useBrowserStore.getState()).toMatchObject({ chrom: 'chr2R', start: 70_000, end: 80_000 });

    // Case 3: Explicit URL coordinates (?chr=&start=&end=) block auto-jump on adoption.
    statusMock.getStatus.mockClear();
    markUrlChoseViewport();
    useBrowserStore.setState({ datasets: [], chrom: 'chr4', start: 10_000, end: 20_000 } as never);
    useServerDatasetsStore.setState({ key: 'k3', steady: 2 });
    expect(await adoptServerDatasetsIfEmpty()).toBe(true);
    expect(statusMock.getStatus).not.toHaveBeenCalled();
    expect(useBrowserStore.getState()).toMatchObject({ chrom: 'chr4', start: 10_000, end: 20_000 });
  });
});
