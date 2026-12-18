import { afterEach, expect, it, vi } from 'vitest';
import { syncBrowserReadOrder } from '../api/jupyter';
import { useBrowserStore } from '../stores/browserStore';

// A headless render runs on the same server as the live browser: it must not replace the notebook's
// view of the live session (its peaks or read order) with the rendered page's.
afterEach(() => {
  delete window.__FIBERBROWSER_RENDER_MODE;
  vi.unstubAllGlobals();
});

function stubFetch() {
  const fetch = vi.fn(async () => new Response(JSON.stringify({ success: true, dataset_id: 'a', count: 1 }), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  }));
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

it('a headless render does not sync its read order or peaks to the notebook', async () => {
  const fetch = stubFetch();
  window.__FIBERBROWSER_RENDER_MODE = true;
  await syncBrowserReadOrder('a', ['one']);
  await useBrowserStore.getState().syncPeaksToBackend();
  expect(fetch).not.toHaveBeenCalled();
});

it('the live browser still syncs both', async () => {
  const fetch = stubFetch();
  await syncBrowserReadOrder('a', ['one']);
  await useBrowserStore.getState().syncPeaksToBackend();
  const urls = fetch.mock.calls.map(call => String((call as unknown[])[0]));
  expect(urls.some(url => url.includes('/jupyter/browser_order'))).toBe(true);
  expect(urls.some(url => url.includes('/jupyter/sync_peaks'))).toBe(true);
});
