/** Merge audit 63 Codex 321 r1 #17 (blocking, browser half): the hub's own SV feed is loaded without the reads hidden
 *  in any panel of its dataset (sv_hidden_reads), and a feed loaded before a Hide read is not merged after it. */
import '../testSetup';
import { afterEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { hubProviders } from '../hub/hubState';
import { loadProviderInputs } from '../hub/providerInputs';
import { clearHubSv, registerSvHubProvider } from './hubProvider';

const view = { chrom: 'chr1', start: 0, end: 10_000 };
afterEach(() => { vi.unstubAllGlobals(); clearHubSv(); useReadActionsStore.setState({ excludedReadIds: {} } as never); });

it('asks without hidden reads and drops the feed when Hide read changes', async () => {
  registerSvHubProvider();
  useBrowserStore.setState({ datasets: [{ id: 'ds', label: 'DS', data_type: 'bam', path: 'x.bam' }],
    panels: [{ id: 'p2', datasetId: 'ds', stateKey: 'p2', contentType: 'dataset' }] } as never);
  useReadActionsStore.setState({ excludedReadIds: { p2: new Set(['carrier']) } } as never);
  const urls: URL[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string) => { urls.push(new URL(url, 'http://x'));
    return new Response(JSON.stringify({ reads: [], sv_summary: { clusters: [{ t: 'D', ref: 1_000, len: 500, support: 3, informative: 9 }], clips: [] } }),
      { headers: { 'Content-Type': 'application/json' } }); }));
  await loadProviderInputs(useBrowserStore.getState(), view as never, new AbortController().signal);
  expect(JSON.parse(urls[0].searchParams.get('sv_hidden_reads')!)).toEqual(['carrier']);
  const sets = () => hubProviders().find(p => p.id === 'sv')!.sets(useBrowserStore.getState(), view as never);
  expect(sets()).toHaveLength(1);
  useReadActionsStore.setState({ excludedReadIds: { p2: new Set(['carrier', 'another']) } } as never);
  expect(sets()).toHaveLength(0);       // loaded under the old hidden set: not this population's
});

it('a panel summary never outcounts the hub feed while reads are hidden (Codex 32 r3 #1)', async () => {
  const { useTrackFeedStore } = await import('../../stores/trackFeedStore');
  registerSvHubProvider();
  useBrowserStore.setState({ datasets: [{ id: 'ds', label: 'DS', data_type: 'bam', path: 'x.bam' }],
    panels: [{ id: 'p2', datasetId: 'ds', stateKey: 'p2', contentType: 'dataset' }] } as never);
  const panelFeed = { datasetId: 'ds', chrom: 'chr1', start: 0, end: 10_000, dataChrom: 'chr1', dataStart: 0, dataEnd: 10_000,
    sv: { clusters: [{ t: 'D', ref: 1_000, len: 500, support: 13, informative: 20 }], clips: [] }, zoomedOut: false, reads: [],
    isReversed: false, sidebarWidth: 0, linkedOffset: 0, panScope: 'main', linked: false };
  useTrackFeedStore.getState().publish('p2', panelFeed as never);
  const sets = () => hubProviders().find(p => p.id === 'sv')!.sets(useBrowserStore.getState(), view as never);
  const carriers = () => JSON.stringify(sets()).match(/"strength":\{"v":(\d+)/)?.[1];
  expect(carriers()).toBe('13');
  useReadActionsStore.setState({ excludedReadIds: { p2: new Set(['c1', 'c2']) } } as never);
  expect(sets()).toHaveLength(0);         // the panel's own summary is not counted while reads are hidden
  useTrackFeedStore.setState({ byStateKey: {} } as never);
});

it('with Spanning on, only feeds judged on the hub view are merged (Codex 321 r3 #15)', async () => {
  const { useTrackFeedStore } = await import('../../stores/trackFeedStore');
  registerSvHubProvider();
  useBrowserStore.setState({ spanningOnly: false, datasets: [{ id: 'ds', label: 'DS', data_type: 'bam', path: 'x.bam' }],
    panels: [{ id: 'p2', datasetId: 'ds', stateKey: 'p2', contentType: 'dataset' }] } as never);
  const narrow = { datasetId: 'ds', chrom: 'chr1', start: 900, end: 2_000, dataChrom: 'chr1', dataStart: 900, dataEnd: 2_000,
    sv: { clusters: [{ t: 'D', ref: 1_000, len: 500, support: 3, informative: 3 }], clips: [] }, zoomedOut: false, reads: [],
    isReversed: false, sidebarWidth: 0, linkedOffset: 0, panScope: 'main', linked: false };
  useTrackFeedStore.getState().publish('p2', narrow as never);
  const support = () => hubProviders().find(p => p.id === 'sv')!.sets(useBrowserStore.getState(), view as never).length || undefined;
  expect(support()).toBeTruthy();                        // Spanning off: nothing is judged on a view
  useBrowserStore.setState({ spanningOnly: true } as never);
  expect(support()).toBeUndefined();                     // judged on [900, 2000), not the hub's [0, 10000)
  useTrackFeedStore.getState().publish('p2', { ...narrow, dataStart: 0, dataEnd: 10_000 } as never);
  expect(support()).toBeTruthy();
  useTrackFeedStore.setState({ byStateKey: {} } as never); useBrowserStore.setState({ spanningOnly: false } as never);
});

it('a panel feed settled under other read filters is not merged (Codex 321 r4 #5)', async () => {
  const { useTrackFeedStore } = await import('../../stores/trackFeedStore');
  const { panelFeedPolicy } = await import('./hubProvider');
  registerSvHubProvider();
  useBrowserStore.setState({ spanningOnly: false, datasets: [{ id: 'ds', label: 'DS', data_type: 'bam', path: 'x.bam' }],
    panels: [{ id: 'p2', datasetId: 'ds', stateKey: 'p2', contentType: 'dataset' }] } as never);
  const feed = { datasetId: 'ds', chrom: 'chr1', start: 0, end: 10_000, dataChrom: 'chr1', dataStart: 0, dataEnd: 10_000,
    sv: { clusters: [{ t: 'D', ref: 1_000, len: 500, support: 8, informative: 16 }], clips: [] }, zoomedOut: false, reads: [],
    isReversed: false, sidebarWidth: 0, linkedOffset: 0, panScope: 'main', linked: false,
    readPolicy: panelFeedPolicy(useBrowserStore.getState(), false) };
  useTrackFeedStore.getState().publish('p2', feed as never);
  const n = () => hubProviders().find(p => p.id === 'sv')!.sets(useBrowserStore.getState(), view as never).length;
  expect(n()).toBe(1);
  useBrowserStore.setState({ spanningOnly: true } as never);   // same view, the inactive panel's feed is not refetched
  expect(n()).toBe(0);
  useBrowserStore.setState({ spanningOnly: false } as never);
  useTrackFeedStore.setState({ byStateKey: {} } as never);
});
