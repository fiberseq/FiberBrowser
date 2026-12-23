/** Merge audit 63 Codex r2 #6 (blocking, 3.2): a graph carrier action sends the reads hidden with Hide read (any panel
 *  of the dataset), and an answer read before a read is hidden is not applied. */
import '../../testSetup';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { useReadActionsStore } from '../../../stores/readActionsStore';

const posted: Array<Record<string, unknown>> = [];
let onPost: () => void = () => undefined;
vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
  posted.push(JSON.parse(String(init.body)));
  onPost();
  return new Response(JSON.stringify({ feature: { id: 'f', bp: 300 }, reads: [{ dataset: 'N', id: 'r1', aid: 'r1', path: 'p', hap: null, status: 'carrier', evidence: 'cigar' }],
    observations: [], counts: {}, notes: [] }), { status: 200 });
}));

import { runCarrierAction } from './actions';
import { STALE } from '../../../utils/featureClustering';

const REF = { registrationId: 'g1', revisions: { package: 'p', graph: 'g', db: 'd', maps: 'm' }, target: 'grch38_chr3', contig: 'chr3', position: 1100 } as never;

describe('graph carriers and Hide read (3.2)', () => {
  beforeEach(() => {
    posted.length = 0; onPost = () => undefined;
    useBrowserStore.setState({ datasets: [{ id: 'N' }], panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'N', stateKey: 'N', subTracks: [] },
      { id: 'p2', contentType: 'dataset', datasetId: 'N', stateKey: 'N:copy', subTracks: [] }] } as never);
    useReadActionsStore.setState({ excludedReadIds: { 'N:copy': new Set(['r9']) } } as never);
  });

  it('the request carries the reads hidden in any panel of the dataset', async () => {
    await runCarrierAction('select', REF);
    expect(posted[0].hidden_reads).toEqual({ N: ['r9'] });
  });

  it('a read hidden while the request runs: the answer is not applied', async () => {
    onPost = () => useReadActionsStore.setState({ excludedReadIds: { 'N:copy': new Set(['r9', 'r1']) } } as never);
    expect(await runCarrierAction('select', REF)).toBe(STALE);
  });
});
