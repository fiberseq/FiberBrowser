import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useConfirmedReadSettings, useLegacyLayerInferenceSync, useReadEndFootprintsSync } from './useReadSettingsSync';
import { useBrowserStore } from '../stores/browserStore';
import { resetExplicitWritesForTests } from './readSettingsJoin';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function Sync() {
  const legacy = useBrowserStore(s => s.legacyLayerInference);
  const size = useBrowserStore(s => s.legacyNucMinSize);
  const hide = useBrowserStore(s => s.hideShortEndFootprints);
  useLegacyLayerInferenceSync(legacy, size, true);
  useReadEndFootprintsSync(hide, true);
  return null;
}
let container: HTMLDivElement, root: Root;
beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  useBrowserStore.setState({ legacyLayerInference: true, legacyNucMinSize: 90, hideShortEndFootprints: true,
    appliedHideShortEndFootprints: true });
  useConfirmedReadSettings.setState({ legacy: null, readEnd: null, revision: 0 });
  resetExplicitWritesForTests();
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});
const calls = (fetch: ReturnType<typeof vi.fn>) => fetch.mock.calls.map(([url, init]) =>
  `${(init as RequestInit | undefined)?.method ?? 'GET'} ${String(url)}`).sort();

const JOIN = '/api/read_settings/join';
/** A server whose workspace has ``held`` set by a client (adopted) or nothing (the page's value applied). */
function server(held: Record<string, Record<string, unknown>>) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? '{}'));
    if (url === JOIN) {
      const [name, value] = Object.entries(body)[0] as [string, Record<string, unknown>];
      const answer = held[name] ? { ...held[name], adopted: true, changed: false } : { ...value, adopted: false, changed: true };
      return new Response(JSON.stringify({ [name]: answer }), { status: 200 });
    }
    return new Response(JSON.stringify({ changed: true, ...body }), { status: 200 });
  });
}
const joins = (fetch: ReturnType<typeof vi.fn>) => fetch.mock.calls.filter(([url]) => url === JOIN)
  .map(([, init]) => Object.keys(JSON.parse(String((init as RequestInit).body)))[0]).sort();

it('a page joining a workspace adopts the read settings a client set there (3.1.5)', async () => {
  const fetch = server({
    legacy_layer_inference: { enabled: false, nuc_min_size: 120 },
    read_end_footprints: { hide_short: false, min_bp: 90, max_end_gap_bp: 30 },
  });
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`, `POST ${JOIN}`]);
  expect(joins(fetch)).toEqual(['legacy_layer_inference', 'read_end_footprints']);
  const s = useBrowserStore.getState();
  expect([s.legacyLayerInference, s.legacyNucMinSize, s.hideShortEndFootprints, s.appliedHideShortEndFootprints])
    .toEqual([false, 120, false, false]);
  expect(useConfirmedReadSettings.getState()).toMatchObject({ legacy: '[false,120]', readEnd: false });
  // Later edits are sent.
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(true); });
  expect(calls(fetch)).toContain('POST /api/read_end_footprints');
});

it('a fresh workspace (nothing set) takes the page\'s settings in the join itself', async () => {
  const fetch = server({});
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  expect(calls(fetch)).toEqual([`POST ${JOIN}`, `POST ${JOIN}`]);
  expect(useConfirmedReadSettings.getState()).toMatchObject({ legacy: '[true,90]', readEnd: true });
});

it('a restore while the page joins is sent, even when it equals the page\'s defaults (Codex r4 #4)', async () => {
  const answers: Array<() => void> = [];
  const fetch = vi.fn((url: string, init?: RequestInit) => {
    if (url !== JOIN) return Promise.resolve(new Response(JSON.stringify({ changed: true, ...JSON.parse(String(init?.body)) }), { status: 200 }));
    const name = Object.keys(JSON.parse(String(init?.body)))[0];
    const held = name === 'read_end_footprints' ? { hide_short: false } : { enabled: false, nuc_min_size: 120 };
    return new Promise<Response>(resolve => answers.push(() => resolve(new Response(
      JSON.stringify({ [name]: { ...held, adopted: true, changed: false } }), { status: 200 }))));
  });
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  // A session file with the page's own defaults (true/90, hide short): explicit, so not replaced.
  await act(async () => { useBrowserStore.setState({ legacyLayerInference: true, legacyNucMinSize: 90, hideShortEndFootprints: true }); });
  await act(async () => { answers.forEach(a => a()); });
  expect(calls(fetch)).toEqual(['POST /api/legacy_layer_inference', 'POST /api/read_end_footprints', `POST ${JOIN}`, `POST ${JOIN}`]);
  const s = useBrowserStore.getState();
  expect([s.legacyLayerInference, s.legacyNucMinSize, s.hideShortEndFootprints]).toEqual([true, 90, true]);
});

it('a restore made before the page joins (even of the defaults) is sent', async () => {
  const fetch = server({ legacy_layer_inference: { enabled: false, nuc_min_size: 120 }, read_end_footprints: { hide_short: false } });
  vi.stubGlobal('fetch', fetch);
  useBrowserStore.setState({ legacyLayerInference: true, legacyNucMinSize: 90, hideShortEndFootprints: true });  // a link
  await act(async () => { root.render(<Sync />); });
  expect(calls(fetch)).toEqual(['POST /api/legacy_layer_inference', 'POST /api/read_end_footprints', `POST ${JOIN}`, `POST ${JOIN}`]);
  expect(useBrowserStore.getState().hideShortEndFootprints).toBe(true);
});

it('a join that fails never sends the page\'s defaults (Codex r4 #2)', async () => {
  vi.useFakeTimers();
  try {
    const fetch = vi.fn(async () => new Response('busy', { status: 503 }));
    vi.stubGlobal('fetch', fetch);
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    await act(async () => { root.render(<Sync />); });
    await act(async () => { await vi.runAllTimersAsync(); });
    expect(calls(fetch).every(c => c === `POST ${JOIN}`)).toBe(true);
    error.mockRestore();
  } finally {
    vi.useRealTimers();
  }
});
