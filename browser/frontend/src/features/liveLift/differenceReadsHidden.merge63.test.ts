/** Merge audit 63 Codex 32 r3 #8: every lifted difference-reads request (inspection, Identify's sequence, the carrier
 *  highlight) leaves out the reads hidden with Hide read in the dataset's panels, named by its caller or not. */
import { afterEach, expect, it, vi } from 'vitest';
import { fetchJson } from '../../api/sharedFetch';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { getDifferenceReads } from './api';
vi.mock('../../api/sharedFetch', async original => ({ ...await original<any>(), fetchJson: vi.fn(async () => ({ rows: [] })) }));
afterEach(() => useReadActionsStore.setState({ excludedReadIds: {} } as never));

it('defaults to the dataset hidden reads', async () => {
  useBrowserStore.setState({ datasets: [{ id: 'L', label: 'L', data_type: 'bam_livelift', path: 'l.bam' }],
    panels: [{ id: 'p', datasetId: 'L', stateKey: 'p', contentType: 'dataset' }] } as never);
  useReadActionsStore.setState({ excludedReadIds: { p: new Set(['r1']) } } as never);
  await getDifferenceReads({ datasetId: 'L', liftKey: 'k', chrom: 'chr1', pos: 10, end: 20, includeSequence: true });
  const url = new URL(String(vi.mocked(fetchJson).mock.calls[0][0]), 'http://x');
  expect(JSON.parse(url.searchParams.get('hidden_reads')!)).toEqual(['r1']);
});
