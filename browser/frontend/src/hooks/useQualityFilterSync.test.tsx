import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useConfirmedQualityFilters, useQualityFilterSync } from './useQualityFilterSync';
import { useBrowserStore } from '../stores/browserStore';
import { adoptIntoStore, resetExplicitWritesForTests } from './readSettingsJoin';
import { lookupExactReadResponse, readRegionGeneration, rememberExactReadResponse } from '../api/loadedReadRegion';
import type { LayerQualityFilter } from '../types';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const filter: LayerQualityFilter = { layer: 'fire', qualityName: 'aq', minValue: 230, enabled: true };
const JOIN = '/api/read_settings/join';
const joined = (adopted: boolean, changed: boolean, filters: unknown[] = [{ layer: 'fire', quality_name: 'aq', min_value: 230 }]) =>
  new Response(JSON.stringify({ quality_filters: { filters, adopted, changed } }), { status: 200 });
const key = '/api/reads/compact?dataset_id=one&start=0&end=100';
const data = { reads: [{ id: 'one', intervals: [[0, 100, 100]] }], width: 100 };
function Sync({ filters, enabled = true }: { filters: LayerQualityFilter[]; enabled?: boolean }) {
  useQualityFilterSync(filters, enabled);
  return null;
}
let container: HTMLDivElement, root: Root;
beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

it('preserves loaded reads and pending fills when session restore copies identical filters', async () => {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => new Response(url === JOIN
    ? JSON.stringify({ quality_filters: { filters: JSON.parse(String(init?.body)).quality_filters.filters, adopted: false, changed: true } })
    : '{}', { status: 200 }));
  vi.stubGlobal('fetch', fetch);
  const refresh = useBrowserStore.getState().refreshGeneration;
  await act(async () => { root.render(<StrictMode><Sync filters={[filter]} /></StrictMode>); });
  // The first sync joins the workspace (one request).
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(useBrowserStore.getState().refreshGeneration).toBe(refresh + 1);
  const generation = readRegionGeneration();
  rememberExactReadResponse(key, data, generation);
  await act(async () => { root.render(<StrictMode><Sync filters={[{ ...filter }]} /></StrictMode>); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(readRegionGeneration()).toBe(generation);
  expect(lookupExactReadResponse(key)).toMatchObject(data);
  rememberExactReadResponse(`${key}&neighbor=1`, data, generation);
  expect(lookupExactReadResponse(`${key}&neighbor=1`)).toMatchObject(data);
  await act(async () => { root.render(<StrictMode><Sync filters={[{ ...filter, minValue: 231 }]} /></StrictMode>); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(lookupExactReadResponse(key)).toBeUndefined();
  expect(useBrowserStore.getState().refreshGeneration).toBe(refresh + 2);
});

it('waits for the confirmed setting before refreshing reads, including the first sync', async () => {
  let complete!: (response: Response) => void;
  const fetch = vi.fn(() => new Promise<Response>(resolve => { complete = resolve; }));
  vi.stubGlobal('fetch', fetch);
  const refresh = useBrowserStore.getState().refreshGeneration;
  await act(async () => { root.render(<Sync filters={[filter]} enabled={false} />); });
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => { root.render(<Sync filters={[filter]} />); });
  expect(useBrowserStore.getState().refreshGeneration).toBe(refresh);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => { complete(joined(false, true)); });  // a fresh workspace: the page's filters applied
  expect(useBrowserStore.getState().refreshGeneration).toBe(refresh + 1);
});

it('keeps cached reads when the server already has the restored quality settings', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => joined(false, false)));
  const refresh = useBrowserStore.getState().refreshGeneration;
  const generation = readRegionGeneration();
  rememberExactReadResponse(key, data, generation);
  await act(async () => { root.render(<Sync filters={[filter]} />); });
  expect(useBrowserStore.getState().refreshGeneration).toBe(refresh);
  expect(lookupExactReadResponse(key)).toMatchObject(data);
});


// --- Joining a workspace whose filters a client already set (3.1.5) ------------------------------------------
function StoreSync() {
  useQualityFilterSync(useBrowserStore(st => st.activeColormap.qualityFilters), true);
  return null;
}
const calls = (fetch: ReturnType<typeof vi.fn>) => fetch.mock.calls.map(([url, init]) =>
  `${(init as RequestInit | undefined)?.method ?? 'GET'} ${String(url)}`);
const serverFilters = { filters: [{ layer: 'nuc', quality_name: 'zq', min_value: 200 }], set: true };

it('a page joining a workspace adopts the filters a client set there instead of sending its defaults', async () => {
  adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [filter] } }));  // this page's default
  resetExplicitWritesForTests();
  const fetch = vi.fn(async () => joined(true, false, serverFilters.filters));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<StrictMode><StoreSync /></StrictMode>); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`]);  // one join; nothing replaced
  expect(useBrowserStore.getState().activeColormap.qualityFilters)
    .toEqual([{ layer: 'nuc', qualityName: 'zq', minValue: 200, enabled: true }]);
  expect(useConfirmedQualityFilters.getState()).toMatchObject({
    key: JSON.stringify([{ layer: 'nuc', quality_name: 'zq', min_value: 200 }]), pending: 0, failed: null });
  // A later edit in this page is sent, as before.
  await act(async () => { useBrowserStore.getState().setQualityFilters([{ ...filter, minValue: 240 }]); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`, 'POST /api/quality_filters']);
});

it('a fresh workspace takes the page\'s filters in the join itself', async () => {
  adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [filter] } }));
  resetExplicitWritesForTests();
  const fetch = vi.fn(async () => joined(false, true));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<StoreSync />); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`]);
  expect(JSON.parse(String((fetch.mock.calls[0] as unknown as [string, RequestInit])[1].body)).quality_filters.filters)
    .toEqual([{ layer: 'fire', quality_name: 'aq', min_value: 230 }]);
  expect(useConfirmedQualityFilters.getState()).toMatchObject({ failed: null, pending: 0 });
});

it('filters a session or link applies while the page joins are sent, not replaced by the server\'s', async () => {
  adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [filter] } }));
  resetExplicitWritesForTests();
  let answer!: (r: Response) => void;
  const fetch = vi.fn((url: string) => (url === JOIN
    ? new Promise<Response>(resolve => { answer = resolve; })
    : Promise.resolve(new Response('{"changed":true}', { status: 200 }))));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<StoreSync />); });
  const restored = [{ layer: 'tf', qualityName: 'tq', minValue: 150, enabled: true }];
  await act(async () => { useBrowserStore.setState(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: restored } })); });
  await act(async () => { answer(joined(true, false, serverFilters.filters)); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`, 'POST /api/quality_filters']);
  expect(JSON.parse(String((fetch.mock.calls[1] as unknown as [string, RequestInit])[1].body)).filters)
    .toEqual([{ layer: 'tf', quality_name: 'tq', min_value: 150 }]);
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toBe(restored);
});

it('a restore of the page\'s own default filters while joining is sent too (Codex r4 #4)', async () => {
  adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [filter] } }));
  resetExplicitWritesForTests();
  let answer!: (r: Response) => void;
  const fetch = vi.fn((url: string) => (url === JOIN
    ? new Promise<Response>(resolve => { answer = resolve; })
    : Promise.resolve(new Response('{"changed":true}', { status: 200 }))));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<StoreSync />); });
  // A session whose filters equal this page's defaults (a new array, the same values).
  await act(async () => { useBrowserStore.setState(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [{ ...filter }] } })); });
  await act(async () => { answer(joined(true, false, serverFilters.filters)); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`, 'POST /api/quality_filters']);
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([filter]);
});

it('a join that fails never sends the page\'s defaults over the workspace (Codex r4 #2)', async () => {
  vi.useFakeTimers();
  try {
    adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [filter] } }));
  resetExplicitWritesForTests();
    const fetch = vi.fn(async () => new Response('busy', { status: 503 }));
    vi.stubGlobal('fetch', fetch);
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    await act(async () => { root.render(<StoreSync />); });
    await act(async () => { await vi.runAllTimersAsync(); });
    expect(calls(fetch).every(c => c === `POST ${JOIN}`)).toBe(true);
    expect(useConfirmedQualityFilters.getState().failed).toBeTruthy();
    // A later edit in this page is the user's: sent.
    await act(async () => { useBrowserStore.getState().setQualityFilters([{ ...filter, minValue: 240 }]); });
    expect(calls(fetch)).toContain('POST /api/quality_filters');
    error.mockRestore();
  } finally {
    vi.useRealTimers();
  }
});
