/** A window adopts the read settings another window set (3.1.5): checked on focus, on becoming visible and on a poll,
 *  against the server's revision. A failed join shows a non-modal warning. */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useConfirmedQualityFilters, useQualityFilterSync } from './useQualityFilterSync';
import { useConfirmedReadSettings, useLegacyLayerInferenceSync, useReadEndFootprintsSync, useReadSettingsWatch } from './useReadSettingsSync';
import { adoptIntoStore, checkServerReadSettings, resetExplicitWritesForTests } from './readSettingsJoin';
import { useBrowserStore } from '../stores/browserStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const JOIN = '/api/read_settings/join';
const fire = { layer: 'fire', qualityName: 'aq', minValue: 230, enabled: true };

function Sync({ poll = 5000 }: { poll?: number }) {
  useQualityFilterSync(useBrowserStore(s => s.activeColormap.qualityFilters), true);
  useLegacyLayerInferenceSync(useBrowserStore(s => s.legacyLayerInference), useBrowserStore(s => s.legacyNucMinSize), true);
  useReadEndFootprintsSync(useBrowserStore(s => s.hideShortEndFootprints), true);
  useReadSettingsWatch(true, poll);
  return null;
}

/** A server: joins take the page's values (revision 1); GET /api/read_settings answers ``state``. */
function server(state: { revision: number; filters: unknown[]; legacy: [boolean, number]; hide: boolean }) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    if (url === JOIN) {
      const [name, value] = Object.entries(body)[0] as [string, Record<string, unknown>];
      return new Response(JSON.stringify({ [name]: { ...value, adopted: false, changed: false }, revision: state.revision }), { status: 200 });
    }
    if (url === '/api/read_settings') return new Response(JSON.stringify({
      revision: state.revision,
      quality_filters: { filters: state.filters, set: true },
      legacy_layer_inference: { enabled: state.legacy[0], nuc_min_size: state.legacy[1], set: true },
      read_end_footprints: { hide_short: state.hide, set: true },
    }), { status: 200 });
    // A settings POST applies to the server.
    if (url === '/api/quality_filters') state.filters = body.filters;
    if (url === '/api/legacy_layer_inference') state.legacy = [body.enabled, body.nuc_min_size];
    if (url === '/api/read_end_footprints') state.hide = body.hide_short;
    return new Response(JSON.stringify({ success: true, changed: true, revision: ++state.revision, ...body }), { status: 200 });
  });
}
const posts = (fetch: ReturnType<typeof vi.fn>) => fetch.mock.calls
  .filter(([url, init]) => (init as RequestInit | undefined)?.method === 'POST' && url !== JOIN).map(([url]) => url);

let container: HTMLDivElement, root: Root;
beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [fire] },
    legacyLayerInference: true, legacyNucMinSize: 90, hideShortEndFootprints: true, error: null } as never));
  useConfirmedQualityFilters.setState({ key: null, revision: 0, pending: 0, failed: null });
  useConfirmedReadSettings.setState({ legacy: null, readEnd: null, revision: 0 });
  resetExplicitWritesForTests();
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('adopts filters and settings another window changed, without sending them back', async () => {
  const state = { revision: 1, filters: [{ layer: 'fire', quality_name: 'aq', min_value: 230 }] as unknown[],
    legacy: [true, 90] as [boolean, number], hide: true };
  const fetch = server(state);
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  // Nothing changed elsewhere: nothing adopted.
  await act(async () => { expect(await checkServerReadSettings()).toBe(false); });
  // Window A moves the workspace.
  Object.assign(state, { revision: 4, filters: [{ layer: 'nuc', quality_name: 'zq', min_value: 150 }], legacy: [false, 120], hide: false });
  const qualityRevision = useConfirmedQualityFilters.getState().revision;
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
  const s = useBrowserStore.getState();
  expect(s.activeColormap.qualityFilters).toEqual([{ layer: 'nuc', qualityName: 'zq', minValue: 150, enabled: true }]);
  expect([s.legacyLayerInference, s.legacyNucMinSize, s.hideShortEndFootprints, s.appliedHideShortEndFootprints])
    .toEqual([false, 120, false, false]);
  expect(useConfirmedQualityFilters.getState()).toMatchObject({
    key: JSON.stringify([{ layer: 'nuc', quality_name: 'zq', min_value: 150 }]), failed: null });
  expect(useConfirmedQualityFilters.getState().revision).toBe(qualityRevision + 1);
  expect(useConfirmedReadSettings.getState()).toMatchObject({ legacy: '[false,120]', readEnd: false });
  await act(async () => { await Promise.resolve(); });
  expect(posts(fetch)).toEqual([]);  // adopted, not echoed
  // A later edit here is this window's own: sent, and its revision noted (no adoption of itself).
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(true); });
  expect(posts(fetch)).toEqual(['/api/read_end_footprints']);
  await act(async () => { expect(await checkServerReadSettings()).toBe(false); });
});

it('never adopts over a write from this window that is still out', async () => {
  const state = { revision: 1, filters: [{ layer: 'fire', quality_name: 'aq', min_value: 230 }] as unknown[],
    legacy: [true, 90] as [boolean, number], hide: true };
  const base = server(state);
  let release!: () => void;
  const fetch = vi.fn((url: string, init?: RequestInit) => (url === '/api/quality_filters'
    ? new Promise<Response>(resolve => { release = () => resolve(base(url, init) as unknown as Response); })
    : base(url, init)));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  await act(async () => { useBrowserStore.getState().setQualityFilters([{ ...fire, minValue: 240 }]); });
  Object.assign(state, { revision: 7, filters: [{ layer: 'nuc', quality_name: 'zq', min_value: 150 }] });
  await act(async () => { expect(await checkServerReadSettings()).toBe(false); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([{ ...fire, minValue: 240 }]);
  await act(async () => { release(); await Promise.resolve(); });
});

it('checks on focus, on becoming visible and on the poll', async () => {
  vi.useFakeTimers();
  const state = { revision: 1, filters: [{ layer: 'fire', quality_name: 'aq', min_value: 230 }] as unknown[],
    legacy: [true, 90] as [boolean, number], hide: true };
  const fetch = server(state);
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync poll={5000} />); await vi.advanceTimersByTimeAsync(10); });
  const gets = () => fetch.mock.calls.filter(([url]) => url === '/api/read_settings').length;
  expect(gets()).toBe(0);
  await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(10); });
  expect(gets()).toBe(1);
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); await vi.advanceTimersByTimeAsync(10); });
  expect(gets()).toBe(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(gets()).toBe(3);
  Object.assign(state, { revision: 2, filters: [{ layer: 'nuc', quality_name: 'zq', min_value: 200 }] });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([{ layer: 'nuc', qualityName: 'zq', minValue: 200, enabled: true }]);
});

it('a failed join shows a non-modal warning, and the window takes the server\'s settings once it answers', async () => {
  vi.useFakeTimers();
  const state = { revision: 3, filters: [{ layer: 'nuc', quality_name: 'zq', min_value: 200 }] as unknown[],
    legacy: [true, 90] as [boolean, number], hide: true };
  const base = server(state);
  let down = true;
  const fetch = vi.fn((url: string, init?: RequestInit) => (down
    ? Promise.resolve(new Response('busy', { status: 503 })) : base(url, init)));
  vi.stubGlobal('fetch', fetch);
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(useBrowserStore.getState().error).toBe("Couldn't read this workspace's read filters; using this window's until the server answers.");
  expect(posts(fetch)).toEqual([]);  // never the page's defaults
  down = false;
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([{ layer: 'nuc', qualityName: 'zq', minValue: 200, enabled: true }]);
  expect(useConfirmedQualityFilters.getState().failed).toBeNull();
  error.mockRestore();
});

// --- Codex round 5 ------------------------------------------------------------------------------------------------
const startState = () => ({ revision: 1, filters: [{ layer: 'fire', quality_name: 'aq', min_value: 230 }] as unknown[],
  legacy: [true, 90] as [boolean, number], hide: true });

it('a write of this window after another window\'s change never hides that change (#1)', async () => {
  const state = startState();
  const fetch = server(state);
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });  // revision 1 seen in full
  state.revision = 2; state.filters = [{ layer: 'nuc', quality_name: 'zq', min_value: 150 }];  // window A
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(false); });  // B's own write: revision 3
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([{ layer: 'nuc', qualityName: 'zq', minValue: 150, enabled: true }]);
  expect(useBrowserStore.getState().hideShortEndFootprints).toBe(false);  // its own write stays
});

it('a change that came back to this window\'s filters still invalidates what it loaded meanwhile (#2)', async () => {
  const state = startState();
  vi.stubGlobal('fetch', server(state));
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });
  const before = { quality: useConfirmedQualityFilters.getState().revision, settings: useConfirmedReadSettings.getState().revision,
    refresh: useBrowserStore.getState().refreshGeneration };
  state.revision = 3;  // A relaxed the cutoff, then restored it
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
  expect(useConfirmedQualityFilters.getState().revision).toBe(before.quality + 1);
  expect(useConfirmedReadSettings.getState().revision).toBeGreaterThan(before.settings);
  expect(useBrowserStore.getState().refreshGeneration).toBeGreaterThan(before.refresh);
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([fire]);
});

it('an explicit restore of the filters this window already shows is sent (#8)', async () => {
  const state = startState();
  const fetch = server(state);
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  state.revision = 2; state.filters = [{ layer: 'nuc', quality_name: 'zq', min_value: 150 }];  // window A, not seen yet
  // A session restore here with the filters this window shows: explicit, so it goes to the server.
  await act(async () => { useBrowserStore.setState(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: [{ ...fire }] } })); });
  expect(posts(fetch)).toEqual(['/api/quality_filters']);
  expect(state.filters).toEqual([{ layer: 'fire', quality_name: 'aq', min_value: 230 }]);
  await act(async () => { await checkServerReadSettings(); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([fire]);
});

it('read-end writes land in the order made (#9)', async () => {
  const state = startState();
  const base = server(state);
  const held: Array<() => void> = [];
  let first = true;
  const fetch = vi.fn((url: string, init?: RequestInit) => {
    if (url === '/api/read_end_footprints' && first) {
      first = false;
      return new Promise<Response>(resolve => held.push(() => resolve(base(url, init) as unknown as Response)));
    }
    return base(url, init);
  });
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(false); });
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(true); });
  // The second write waits for the first.
  expect(posts(fetch)).toEqual(['/api/read_end_footprints']);
  await act(async () => { held.forEach(h => h()); await new Promise(r => setTimeout(r, 0)); });
  const bodies = fetch.mock.calls.filter(([url]) => url === '/api/read_end_footprints')
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)).hide_short);
  expect(bodies).toEqual([false, true]);
  expect(useBrowserStore.getState().appliedHideShortEndFootprints).toBe(true);
});

it('waits while this window has foreground requests out (a scan, a filter, an export) (#4, #6)', async () => {
  const state = startState();
  const base = server(state);
  let release!: () => void;
  const fetch = vi.fn((url: string, init?: RequestInit) => (url === '/api/scan_peaks'
    ? new Promise<Response>(resolve => { release = () => resolve(new Response('{}', { status: 200 })); })
    : base(url, init)));
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });
  const { fetchApiResponse } = await import('../api/sharedFetch');
  const scan = fetchApiResponse('/api/scan_peaks', { method: 'POST', body: '{}' });
  state.revision = 2; state.filters = [{ layer: 'nuc', quality_name: 'zq', min_value: 150 }];
  await act(async () => { expect(await checkServerReadSettings()).toBe(false); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([fire]);
  await act(async () => { release(); await scan; });
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
});

// --- Codex round 6 ------------------------------------------------------------------------------------------------
it('an unchanged write of this window never claims another window\'s revision (r6 #1)', async () => {
  const state = startState();
  const base = server(state);
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/api/read_end_footprints') {  // B re-sends its current value: the server answers changed:false
      return new Response(JSON.stringify({ success: true, changed: false, hide_short: true, revision: state.revision }), { status: 200 });
    }
    return base(url, init);
  });
  vi.stubGlobal('fetch', fetch);
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });
  state.revision = 2; state.filters = [];  // window A clears the filter
  await act(async () => { useBrowserStore.getState().setHideShortEndFootprints(true); });  // explicit, same value
  await act(async () => { await checkServerReadSettings(); });
  expect(useBrowserStore.getState().activeColormap.qualityFilters).toEqual([]);
});

it('a change between joining and the first check invalidates reads loaded meanwhile (r6 #2)', async () => {
  const state = startState();
  vi.stubGlobal('fetch', server(state));
  await act(async () => { root.render(<Sync />); });  // joined at revision 1
  const before = useConfirmedQualityFilters.getState().revision;
  state.revision = 3;  // another window cleared the filter and set it back
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
  expect(useConfirmedQualityFilters.getState().revision).toBe(before + 1);
});

it('background requests (status polls) don\'t hold adoption off (r6 #6)', async () => {
  const state = startState();
  const base = server(state);
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => (url === '/api/status'
    ? new Promise<Response>(() => {}) : base(url, init))));
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });
  const { fetchApiResponse } = await import('../api/sharedFetch');
  void fetchApiResponse('/api/status');  // never answers
  state.revision = 2; state.filters = [];
  await act(async () => { expect(await checkServerReadSettings()).toBe(true); });
});

it('an internal no-op update is not an explicit write; loading a saved colour map is (r6 #7, #9)', async () => {
  const { explicitWrites } = await import('./readSettingsJoin');
  useBrowserStore.setState(st => st);
  expect([explicitWrites('quality_filters'), explicitWrites('legacy_layer_inference'), explicitWrites('read_end_footprints')])
    .toEqual([0, 0, 0]);
  adoptIntoStore(st => ({ savedColormaps: [{ ...st.activeColormap, name: 'preset' }] } as never));
  useBrowserStore.getState().loadColormap('preset');
  expect(explicitWrites('quality_filters')).toBe(1);
});

it('adoption moves the read-settings epoch, so a scan made before it is stale (r6 #4)', async () => {
  const { readSettingsEpoch } = await import('./readSettingsJoin');
  const { peakScanScope } = await import('../utils/peakScanScope');
  const state = startState();
  vi.stubGlobal('fetch', server(state));
  await act(async () => { root.render(<Sync />); });
  await act(async () => { await checkServerReadSettings(); });
  const epoch = readSettingsEpoch();
  const scope = peakScanScope(useBrowserStore.getState(), 'r');
  state.revision = 2; state.filters = [];
  await act(async () => { await checkServerReadSettings(); });
  expect(readSettingsEpoch()).toBeGreaterThan(epoch);
  expect(peakScanScope(useBrowserStore.getState(), 'r')).not.toBe(scope);
});
