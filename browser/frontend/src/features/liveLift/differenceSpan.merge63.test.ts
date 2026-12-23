/** Merge audit 63 Codex 32 r3 #12 (browser half): with Spanning reads only, difference-reads requests carry the panel
 *  view the inspected reads must span. */
import { afterEach, expect, it, vi } from 'vitest';
import { fetchJson } from '../../api/sharedFetch';
import { useBrowserStore } from '../../stores/browserStore';
import { getDifferenceReads } from './api';
vi.mock('../../api/sharedFetch', async original => ({ ...await original<any>(), fetchJson: vi.fn(async () => ({ rows: [] })) }));
const initial = useBrowserStore.getState();
afterEach(() => { useBrowserStore.setState(initial, true); vi.clearAllMocks(); });

it('sends the panel view only with Spanning on', async () => {
  useBrowserStore.setState({ chrom: 'chr1', start: 1000, end: 9000, spanningOnly: false, datasets: [{ id: 'L', data_type: 'bam_livelift' }], panels: [] } as never);
  await getDifferenceReads({ datasetId: 'L', liftKey: 'k', chrom: 'chr1', pos: 5000, end: 5001 });
  useBrowserStore.setState({ spanningOnly: true } as never);
  await getDifferenceReads({ datasetId: 'L', liftKey: 'k', chrom: 'chr1', pos: 5000, end: 5001 });
  const [off, on] = vi.mocked(fetchJson).mock.calls.map(c => new URL(String(c[0]), 'http://x').searchParams);
  expect(off.get('view_start')).toBeNull();
  expect([on.get('view_start'), on.get('view_end')]).toEqual(['1000', '9000']);
});

it('the workspace inspect sends the view with Spanning on', async () => {
  const { inspectDifference } = await import('../differences/api');
  useBrowserStore.setState({ chrom: 'chr1', start: 1000, end: 9000, spanningOnly: true, datasets: [{ id: 'L', data_type: 'bam_livelift' }], panels: [] } as never);
  await inspectDifference({ dataset_id: 'L', chrom: 'chr1', start: 4000, end: 6000, target: {} as never }, {} as never);
  const body = JSON.parse(String((vi.mocked(fetchJson).mock.calls.at(-1)![1] as RequestInit).body));
  expect(body.view).toEqual([1000, 9000]);
});

it('the initiating panel decides the view, not another panel of the dataset (Codex 321 r3 #14)', async () => {
  const { differenceSpanView } = await import('./api');
  const s = { ...useBrowserStore.getState(), chrom: 'chr1', start: 100, end: 900, spanningOnly: true, navigationMode: 'perPanel',
    selectedDatasets: new Set(['p1']), datasets: [{ id: 'L', data_type: 'bam_livelift' }],
    panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'L' },
      { id: 'p2', contentType: 'dataset', datasetId: 'L', viewportOverride: { chrom: 'chr1', start: 400, end: 600 } }] } as never;
  expect(differenceSpanView('L', 'chr1', s)).toEqual([100, 900]);
  expect(differenceSpanView('L', 'chr1', s, 'p2')).toEqual([400, 600]);
});

it('the Reads lane discovery carries the toggles and the panel view (Codex 321 r3 #3)', async () => {
  const { readDiscoveryBody } = await import('../differences/api');
  const s = { ...useBrowserStore.getState(), chrom: 'chr1', start: 1000, end: 9000, spanningOnly: true, showDuplicateReads: true,
    showQcFailReads: true, datasets: [{ id: 'L', data_type: 'bam_livelift' }], panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'L' }] } as never;
  const b = readDiscoveryBody('L', 'chr1', 1000, 9000, 'p1', s);
  expect([b.include_duplicates, b.include_qcfail, b.view]).toEqual([true, true, [1000, 9000]]);
  expect(readDiscoveryBody('L', 'chr1', 1000, 9000, 'p1', { ...(s as object), spanningOnly: false, showDuplicateReads: false } as never))
    .not.toHaveProperty('view');
});
