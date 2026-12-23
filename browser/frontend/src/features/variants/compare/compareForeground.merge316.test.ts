/** 3.1.5 merge-up (Codex 321 #4): Compare's Quantify request counts as foreground work while it runs (the shared
 *  transport), so the cross-window settings watcher (hooks/readSettingsJoin.ts, which waits for readIdleToken) does
 *  not adopt another window's settings and abort it midway; it is still listed by the activity tracker. */
import '../../testSetup';
import { afterEach, expect, it, vi } from 'vitest';
import { readIdleToken } from '../../../api/sharedFetch';
import { fetchVariantQuant } from './compareModel';

afterEach(() => { vi.unstubAllGlobals(); });

it('a running Compare Quantify keeps the reads busy and is listed, until it answers', async () => {
  let answer!: (r: Response) => void;
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(res => { answer = res; })));
  expect(readIdleToken()).toBeDefined();
  const ref = { kind: 'sv', dataset_id: 'ds1', chrom: 'chr1', start: 100, end: 200 } as never;
  const pending = fetchVariantQuant({ ref, datasets: [{ dataset_id: 'ds1' }], comparison: 'carriers', options: {}, measures: [],
    policy: {} as never } as never);
  await vi.waitFor(() => expect(answer).toBeTypeOf('function'));
  expect(readIdleToken()).toBeUndefined();
  answer(new Response(JSON.stringify({ observations: [], counts: {}, notes: [], header: [] }), { headers: { 'Content-Type': 'application/json' } }));
  await pending.catch(() => undefined);
  await vi.waitFor(() => expect(readIdleToken()).toBeDefined());
});

it('stays foreground until its body is read, and keeps the loaded reads (Codex follow-up)', async () => {
  const { readRegionGeneration } = await import('../../../api/loadedReadRegion');
  let push!: (chunk: string) => void; let close!: () => void;
  const body = new ReadableStream<Uint8Array>({ start(c) {
    push = s => c.enqueue(new TextEncoder().encode(s)); close = () => c.close(); } });
  let headers!: () => void;
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(res => {
    headers = () => res(new Response(body, { headers: { 'Content-Type': 'application/json' } })); })));
  const generation = readRegionGeneration();
  const ref = { kind: 'sv', dataset_id: 'ds1', chrom: 'chr1', start: 100, end: 200 } as never;
  const pending = fetchVariantQuant({ ref, datasets: [{ dataset_id: 'ds1' }], comparison: 'carriers', options: {}, measures: [],
    policy: {} as never } as never);
  await vi.waitFor(() => expect(headers).toBeTypeOf('function'));
  headers();
  await new Promise(r => setTimeout(r, 20));
  expect(readIdleToken()).toBeUndefined();
  push(JSON.stringify({ observations: [], counts: {}, notes: [], header: [] })); close();
  await pending.catch(() => undefined);
  await vi.waitFor(() => expect(readIdleToken()).toBeDefined());
  expect(readRegionGeneration()).toBe(generation);
});
