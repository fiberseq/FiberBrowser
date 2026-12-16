import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { MiniReadStrip } from './MiniReadStrip';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement, root: Root;
const urls: string[] = [];
beforeEach(() => {
  vi.useFakeTimers();
  urls.length = 0;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async url => { urls.push(String(url)); return new Response(JSON.stringify({ reads: [], total: 0 }), { status: 200 }); });
  useBrowserStore.setState({ chrom: 'chrT', start: 1000, end: 2000, chroms: [{ name: 'chrT', size: 100000 }] as any, minFootprints: 5 });
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.restoreAllMocks(); });

it('a read-filter change refetches the strip (audit 63 B-M7)', async () => {
  await act(async () => { root.render(<MiniReadStrip datasetId="d" label="D" />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(200); });
  const before = urls.filter(u => u.includes('/api/reads/compact')).length;
  expect(before).toBe(1);
  await act(async () => { useBrowserStore.setState({ minFootprints: 0 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(200); });
  expect(urls.filter(u => u.includes('/api/reads/compact')).length).toBe(2);
  expect(urls.at(-1)).toContain('min_footprints=0');
});
