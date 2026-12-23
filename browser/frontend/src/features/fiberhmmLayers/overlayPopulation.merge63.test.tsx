/** Merge audit 63 Codex 321 r3 #8 (browser half): the overlay request carries the panel's Hide read, and a change of
 *  any read filter (Spanning, Min footprints...) asks again instead of serving the cached overlay. */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { overlayQuery } from './model';
import { useFiberhmmReadLayers } from './useFiberhmmReadLayers';
import { setLayerSettings } from './state';
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const initial = useBrowserStore.getState();
afterEach(() => { useBrowserStore.setState(initial, true); vi.unstubAllGlobals(); vi.useRealTimers(); });

it('the query carries the hidden reads', () => {
  const q = overlayQuery('d', 'chr1', 0, 100, { sv: true, var: false, minMapq: 0, hideSupplementary: false, linkSplit: true } as never, 50,
    { hiddenReads: ['b', 'a'] })!;
  expect(new URL(q, 'http://x').searchParams.get('hidden_reads')).toBe('["a","b"]');
});

it('a read-filter change asks again', async () => {
  vi.useFakeTimers();
  const urls: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (u: string) => { urls.push(u);
    return new Response(JSON.stringify({ dataset_id: 'd', region: { chrom: 'chr1', start: 0, end: 100 }, reads: {}, pieces: [] }),
      { headers: { 'Content-Type': 'application/json' } }); }));
  const ds = { id: 'd', data_type: 'bigbed', layer_type: 'footprint', companion_layers: { sv: ['x.bb'] } };
  setLayerSettings?.('d', { sv: true } as never);
  function Probe() { useFiberhmmReadLayers(ds as never, 'chr1', 0, 100, 50, new Set(['r1'])); return null; }
  const root = createRoot(document.createElement('div'));
  await act(async () => { root.render(<Probe />); });
  await act(async () => { vi.advanceTimersByTime(300); });
  const n = urls.length;
  expect(n).toBeGreaterThan(0);
  await act(async () => { useBrowserStore.setState({ spanningOnly: !useBrowserStore.getState().spanningOnly } as never); });
  await act(async () => { vi.advanceTimersByTime(300); });
  expect(urls.length).toBe(n + 1);
  act(() => root.unmount());
});

it('Codex 321 r4 #8: the track\'s effective Spanning goes on the query, false included', () => {
  const q = (spanning: boolean) => new URL(overlayQuery('d', 'chr1', 0, 100, { sv: true, var: false, minMapq: 0, hideSupplementary: false, linkSplit: true } as never, 50,
    { spanning })!, 'http://x').searchParams.get('spanning');
  expect([q(true), q(false)]).toEqual(['true', 'false']);
});

it('Codex 321 r4 #7: with Spanning on, an overlay of another view is not kept while the next one loads', async () => {
  vi.useFakeTimers();
  let n = 0;
  vi.stubGlobal('fetch', vi.fn(async () => {
    n += 1;
    if (n > 1) return new Promise<Response>(() => {});
    return new Response(JSON.stringify({ dataset_id: 'd', region: { chrom: 'chr1', start: 40, end: 60 }, reads: {}, pieces: [] }),
      { headers: { 'Content-Type': 'application/json' } });
  }));
  const ds = { id: 'd', data_type: 'bigbed', layer_type: 'footprint', companion_layers: { sv: ['x.bb'] } };
  setLayerSettings('d', { sv: true } as never);
  const seen: unknown[] = [];
  function Probe({ s, e, span }: { s: number; e: number; span: boolean }) {
    seen.push(useFiberhmmReadLayers(ds as never, 'chr1', s, e, 50, null, span).overlay); return null;
  }
  for (const span of [true, false]) {
    n = 0; seen.length = 0;
    const root = createRoot(document.createElement('div'));
    await act(async () => { root.render(<Probe s={40} e={60} span={span} />); });
    await act(async () => { vi.advanceTimersByTime(300); });
    await act(async () => { await Promise.resolve(); });
    expect(seen.at(-1)).not.toBeNull();
    await act(async () => { root.render(<Probe s={0} e={100} span={span} />); });
    expect(seen.at(-1) === null).toBe(span);   // Spanning on: dropped; off: kept (no flicker on pan)
    act(() => root.unmount());
  }
});
