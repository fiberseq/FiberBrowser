/** Merge audit 63 Codex 321 r3 #16: Show insert expanded ranks the insertions in view by the reads the panel shows:
 *  the toggles, the Spanning view and Hide read go on the list request. */
import { afterEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { insertionClustersInView } from './api';

const initial = useBrowserStore.getState();
afterEach(() => { useBrowserStore.setState(initial, true); useReadActionsStore.setState({ excludedReadIds: {} } as never); vi.unstubAllGlobals(); });

it('sends the toggles, the view with Spanning on, and the hidden reads', async () => {
  const urls: URL[] = [];
  vi.stubGlobal('fetch', vi.fn(async (u: string) => { urls.push(new URL(u, 'http://x'));
    return new Response(JSON.stringify({ success: true, clusters: [] }), { headers: { 'Content-Type': 'application/json' } }); }));
  useBrowserStore.setState({ spanningOnly: true, showDuplicateReads: true, datasets: [{ id: 'a', data_type: 'bam' }],
    panels: [{ id: 'a', datasetId: 'a', stateKey: 'a', contentType: 'dataset' }] } as never);
  useReadActionsStore.setState({ excludedReadIds: { a: new Set(['r1']) } } as never);
  await insertionClustersInView('a', 'chr1', 100, 900, 50);
  const p = urls[0].searchParams;
  expect([p.get('include_duplicates'), p.get('view_start'), p.get('view_end')]).toEqual(['true', '100', '900']);
  expect(JSON.parse(p.get('hidden_reads')!)).toEqual(['r1']);
});
