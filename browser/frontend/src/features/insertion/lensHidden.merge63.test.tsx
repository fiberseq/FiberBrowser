/** Merge audit 63 Codex 321 r2 #6 (blocking, browser half): the hosted insertion lens and the lifted read inspector
 *  ask for their reads with Hide read (any panel of the dataset), and ask again when it changes. */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { forgetRememberedState } from '../../hooks/useRememberedState';
import { resetPanelMemory } from '../panelMemory';
import { InsertionLensPanel } from './InsertionLensPanel';
import { getDifferenceReads } from '../liveLift/api';
import { datasetHiddenJson } from './datasetHidden';
vi.mock('../../components/tracks/read-track/ReadTrackCanvas', () => ({ drawReadTrack: vi.fn() }));
vi.mock('./IdentifyTab', () => ({ IdentifyTab: () => null, identifyLens: vi.fn(), lensIdentifyKey: () => '' }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root, container: HTMLDivElement, urls: URL[];
let initial: ReturnType<typeof useBrowserStore.getState>;
beforeEach(() => {
  initial = useBrowserStore.getState();
  resetPanelMemory(); forgetRememberedState('insertion-lens');
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} });
  urls = [];
  vi.stubGlobal('fetch', vi.fn((url: string) => { urls.push(new URL(url, 'http://x')); return new Promise<Response>(() => {}); }));
  useReadActionsStore.setState({ excludedReadIds: {} } as never);
  useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 10000, datasets: [{ id: 'a', data_type: 'bam' }],
    panels: [{ id: 'a', datasetId: 'a', stateKey: 'a', contentType: 'dataset' }, { id: 'a2', datasetId: 'a', stateKey: 'a2', contentType: 'dataset' },
      { id: 'lens', contentType: 'insertion-lens', insertionLens: { datasetId: 'a', chrom: 'chr1', pos: 1000, ref: 1000, len: 100, tolerance: 20, lenMin: 50, flank: 500 } }] } as never);
  container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  useReadActionsStore.setState({ excludedReadIds: {} } as never); useBrowserStore.setState(initial, true); });

const lensUrls = () => urls.filter(u => u.pathname === '/api/insertions/lens');

it('the hosted lens asks again, without the read hidden in another panel of its dataset', async () => {
  await act(async () => { root.render(<InsertionLensPanel />); });
  expect(lensUrls()).toHaveLength(1);
  expect(lensUrls()[0].searchParams.get('hidden_reads')).toBeNull();
  await act(async () => { useReadActionsStore.setState({ excludedReadIds: { a2: new Set(['carrier-1']) } } as never); });
  expect(lensUrls()).toHaveLength(2);
  expect(JSON.parse(lensUrls()[1].searchParams.get('hidden_reads')!)).toEqual(['carrier-1']);
});

it('the lifted read inspector sends Hide read', async () => {
  useReadActionsStore.setState({ excludedReadIds: { a: new Set(['r2', 'r1']) } } as never);
  expect(datasetHiddenJson('a')).toBe('["r1","r2"]');
  void getDifferenceReads({ datasetId: 'a', liftKey: 'k', chrom: 'chr1', pos: 10, end: 11, hiddenReads: datasetHiddenJson('a') });
  const u = urls.find(x => x.pathname === '/api/lift/difference_reads')!;
  expect(JSON.parse(u.searchParams.get('hidden_reads')!)).toEqual(['r1', 'r2']);
});

it('the read-menu seek ranks clusters with the lens reads: Hide read, the toggles and the Spanning view (Codex 32 r3 #9, #13)', async () => {
  useReadActionsStore.setState({ excludedReadIds: { a2: new Set(['carrier-1']) } } as never);
  useBrowserStore.setState(s => ({ showDuplicateReads: true, spanningOnly: true,
    panels: s.panels.map(p => (p.id === 'lens' ? { ...p, insertionLens: { seek: true, datasetId: 'a', chrom: 'chr1', pos: 1000 } } : p)) }) as never);
  await act(async () => { root.render(<InsertionLensPanel />); });
  const seek = urls.filter(u => u.pathname === '/api/insertions/clusters').at(-1)!;
  expect(JSON.parse(seek.searchParams.get('hidden_reads')!)).toEqual(['carrier-1']);
  expect(seek.searchParams.get('include_duplicates')).toBe('true');
  expect([seek.searchParams.get('view_start'), seek.searchParams.get('view_end')]).toEqual(['0', '10000']);
});

it('a pending seek asks again when the Spanning view moves (Codex 321 r3 #17)', async () => {
  useBrowserStore.setState(s => ({ spanningOnly: true,
    panels: s.panels.map(p => (p.id === 'lens' ? { ...p, insertionLens: { seek: true, datasetId: 'a', chrom: 'chr1', pos: 1000 } } : p)) }) as never);
  await act(async () => { root.render(<InsertionLensPanel />); });
  const seeks = () => urls.filter(u => u.pathname === '/api/insertions/clusters');
  const n = seeks().length;
  await act(async () => { useBrowserStore.setState({ start: 500, end: 2000 } as never); });
  expect(seeks().length).toBe(n + 1);
  expect([seeks().at(-1)!.searchParams.get('view_start'), seeks().at(-1)!.searchParams.get('view_end')]).toEqual(['500', '2000']);
});
