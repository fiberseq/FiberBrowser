import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ACTIVITY_DELAY_MS, PUBLISH_MS, activityText, flushActivities, beginActivity, nextReveal, panelActivity, resetActivities, syncActivity,
  trackActivity, useActivityStore, visibleActivities,
} from './activityStore';
import { BODY_GRACE_MS, beginRequestActivity, defaultActivityLabel, isQuietRequest, trackedFetch } from '../api/trackedFetch';
import { fetchApiResponse, fetchJson } from '../api/sharedFetch';
import { browserMirrors, featureJobMirrors, liveJobMirrors } from '../hooks/useActivityMirrors';

const acts = () => { flushActivities(); return useActivityStore.getState().activities; };

describe('activity store', () => {
  beforeEach(() => resetActivities());

  it('begins, updates and ends an activity (end is idempotent)', () => {
    const h = beginActivity({ label: 'Loading reads…', scope: ['A'] });
    expect(Object.values(acts())).toHaveLength(1);
    h.update({ progress: { done: 10, total: 100, unit: 'reads' } });
    expect(activityText(acts()[h.id])).toBe(`Loading reads… 10 / ${(100).toLocaleString()} reads`);
    h.end(); h.end();
    expect(acts()).toEqual({});
  });

  it('shows nothing for work under the 250 ms delay', () => {
    const t0 = 1_000_000;
    beginActivity({ label: 'Clustering…', startedAt: t0 });
    expect(visibleActivities(acts(), t0 + ACTIVITY_DELAY_MS - 1)).toEqual([]);
    expect(nextReveal(acts(), t0 + 100)).toBe(ACTIVITY_DELAY_MS - 100);
    expect(visibleActivities(acts(), t0 + ACTIVITY_DELAY_MS).map(a => a.label)).toEqual(['Clustering…']);
    expect(nextReveal(acts(), t0 + ACTIVITY_DELAY_MS)).toBeNull();
  });

  it('a panel names its highest-ranked visible activity: refill over the read reload it causes', () => {
    const t0 = 5_000;
    syncActivity('reads', { label: 'Updating reads…', scope: ['A'], rank: 1 });
    useActivityStore.setState(s => ({ activities: { ...s.activities, reads: { ...s.activities.reads, startedAt: t0 } } }));
    beginActivity({ label: 'Filling from all reads…', scope: ['A'], rank: 3, startedAt: t0 + 10 });
    beginActivity({ label: 'Loading reads…', scope: ['B'], startedAt: t0 });
    expect(panelActivity(acts(), 'A', t0 + 1000)?.label).toBe('Filling from all reads…');
    expect(panelActivity(acts(), 'B', t0 + 1000)?.label).toBe('Loading reads…');
    expect(panelActivity(acts(), 'C', t0 + 1000)).toBeNull();
  });

  it('a request listed under a task, or claimed by a running state, is not listed on its own', () => {
    const t0 = 0;
    const task = beginActivity({ label: 'Reassigning reads to clusters…', startedAt: t0 });
    beginActivity({ label: 'Assigning reads to clusters…', path: '/api/assign_to_clusters', parent: task.id, startedAt: t0 });
    beginActivity({ label: 'Filling from all reads…', claims: ['/api/reads/compact'], startedAt: t0 });
    beginActivity({ label: 'Loading reads…', path: '/api/reads/compact', startedAt: t0 });
    expect(visibleActivities(acts(), 1000).map(a => a.label)).toEqual(['Reassigning reads to clusters…', 'Filling from all reads…']);
    task.end();
    // Its task ended first: the request shows on its own.
    expect(visibleActivities(acts(), 1000).map(a => a.label)).toContain('Assigning reads to clusters…');
  });

  it('syncActivity keeps the start time while the same state stays set', () => {
    syncActivity('m:x', { label: 'Loading reads…', scope: ['A'] });
    const started = acts()['m:x'].startedAt;
    syncActivity('m:x', { label: 'Loading reads…', scope: ['A'] });
    syncActivity('m:x', { label: 'Loading reads…', scope: ['A'], progress: { done: 3 } });
    expect(acts()['m:x'].startedAt).toBe(started);
    syncActivity('m:x', null);
    expect(acts()).toEqual({});
  });

  it('trackActivity lasts until the work settles, and its requests are listed under it', async () => {
    let release!: () => void;
    const p = trackActivity('Reassigning reads to clusters…', () => {
      const h = beginRequestActivity('/api/assign_to_clusters?chrom=chr1', { method: 'POST' });
      return new Promise<void>(r => { release = () => { h?.end(); r(); }; });
    }, { scope: ['A'] });
    const all = Object.values(acts());
    expect(all).toHaveLength(2);
    const task = all.find(a => !a.path)!;
    expect(all.find(a => a.path)!.parent).toBe(task.id);
    release();
    await p;
    expect(acts()).toEqual({});
  });

  it('trackActivity ends on a synchronous throw', () => {
    expect(() => trackActivity('x', () => { throw new Error('boom'); })).toThrow('boom');
    expect(acts()).toEqual({});
  });
});

describe('request tracking (api/trackedFetch.ts, api/sharedFetch.ts)', () => {
  beforeEach(() => resetActivities());
  afterEach(() => vi.unstubAllGlobals());

  it('labels requests by path, and leaves background work out', () => {
    expect(defaultActivityLabel('/api/reads/compact')).toBe('Loading reads…');
    expect(defaultActivityLabel('/api/cluster_all')).toBe('Clustering…');
    expect(defaultActivityLabel('/api/assign_to_clusters')).toBe('Assigning reads to clusters…');
    expect(defaultActivityLabel('/api/something_new')).toBe('Working…');
    expect(defaultActivityLabel('/api/reads/export_bam')).toBe('Exporting…');
    expect(defaultActivityLabel('/api/reads/stats')).toBe('Counting reads…');
    expect(isQuietRequest('/api/render/live_state')).toBe(true);
    expect(isQuietRequest('/api/tabs/heartbeat')).toBe(true);
    expect(isQuietRequest('/api/dafc/status')).toBe(true);
    expect(isQuietRequest('/api/nuc/jobs/abc')).toBe(true);
    expect(isQuietRequest('/api/reads/compact', { priority: 'low' })).toBe(true);
    expect(isQuietRequest('/api/x', { keepalive: true })).toBe(true);
    expect(isQuietRequest('/api/reads/compact')).toBe(false);
    expect(isQuietRequest('/api/nuc/jobs')).toBe(false);
    expect(isQuietRequest('/api/linked/session/abc')).toBe(true);
    expect(isQuietRequest('/api/linked/session/abc', { method: 'DELETE' })).toBe(false);
    expect(isQuietRequest('/api/footprint/consensus/jobs/j1')).toBe(true);
    expect(isQuietRequest('/api/footprint/consensus/jobs/j1', { method: 'DELETE' })).toBe(false);
    expect(isQuietRequest('/api/hub/assoc/jobs/j1')).toBe(true);
    expect(isQuietRequest('/api/library')).toBe(true);
  });

  it('a request is one activity while it runs (fetchJson: until its body is read), with the caller\'s label', async () => {
    let resolve!: (r: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(r => { resolve = r; })));
    const pending = fetchJson('/api/cluster_all?chrom=chr1', { method: 'POST', body: '{}', activity: { label: 'Reclustering…', scope: ['A'] } } as RequestInit);
    await Promise.resolve();
    const listed = Object.values(acts());
    expect(listed).toHaveLength(1);
    expect(listed[0]).toMatchObject({ label: 'Reclustering…', scope: ['A'], path: '/api/cluster_all' });
    resolve(new Response(JSON.stringify({ ok: 1 }), { headers: { 'content-type': 'application/json' } }));
    await expect(pending).resolves.toEqual({ ok: 1 });
    expect(acts()).toEqual({});
  });

  it('fetchApiResponse and trackedFetch are tracked until the body is read; the activity option never reaches fetch', async () => {
    const native = vi.fn(async (_input: unknown, _init?: RequestInit) => new Response('{"a":1}'));
    vi.stubGlobal('fetch', native);
    const response = await fetchApiResponse('/api/coverage?chrom=chr1');
    // Headers arrived; the body is not read yet: still listed.
    expect(Object.values(acts()).map(a => a.label)).toEqual(['Loading coverage…']);
    await response.json();
    expect(acts()).toEqual({});
    const viaClone = await trackedFetch('/api/graph/subgraph', { activity: { label: 'Loading graph…' }, onReadProgress: () => {} } as RequestInit);
    expect(Object.values(acts()).map(a => a.label)).toEqual(['Loading graph…']);
    await viaClone.clone().text();
    expect(acts()).toEqual({});
    expect(native.mock.calls.every(([, init]) => !(init && ('activity' in init || 'onReadProgress' in init)))).toBe(true);
  });

  it('a response nobody reads ends its activity after the grace period', async () => {
    vi.useFakeTimers();
    try {
      vi.stubGlobal('fetch', vi.fn(async () => new Response('')));
      await trackedFetch('/api/datasets/remove', { method: 'POST' });
      expect(Object.values(acts())).toHaveLength(1);
      vi.advanceTimersByTime(BODY_GRACE_MS + 1);
      expect(acts()).toEqual({});
    } finally { vi.useRealTimers(); }
  });

  it('a request names its dataset; a panel\'s read load claims only its own dataset\'s reads', () => {
    // The panel's own load (tagged), a Plots read of the same dataset, another panel's dataset.
    beginRequestActivity('/api/reads/compact?chrom=chr1&dataset_id=A', { activity: { tag: 'readtrack' } });
    beginRequestActivity('/api/reads/compact?chrom=chr2&dataset_id=A', { activity: { label: 'Computing plot…' } });
    beginRequestActivity('/api/reads/compact?chrom=chr1&dataset_id=B');
    syncActivity('m:reads:A', { label: 'Loading reads…', scope: ['A'], claims: ['@readtrack#A'], requires: ['@readtrack#A'] });
    const listed = visibleActivities(acts(), Date.now() + 1000);
    expect(listed.map(a => a.datasetIds?.join(',') ?? a.id)).toEqual(['A', 'B', 'm:reads:A']);
    expect(listed[0].label).toBe('Computing plot…');
  });

  it('requests finishing one by one publish at most every PUBLISH_MS', () => {
    vi.useFakeTimers();
    try {
      const handles = Array.from({ length: 800 }, (_, i) => beginRequestActivity(`/api/reads/compact?dataset_id=d${i % 4}&i=${i}`));
      vi.advanceTimersByTime(PUBLISH_MS);
      let updates = 0;
      const off = useActivityStore.subscribe(() => { updates += 1; });
      for (const h of handles) { h?.end(); vi.advanceTimersByTime(1); }
      vi.advanceTimersByTime(PUBLISH_MS);
      off();
      expect(useActivityStore.getState().activities).toEqual({});
      expect(updates).toBeLessThanOrEqual(Math.ceil(800 / PUBLISH_MS) + 1);
    } finally { vi.useRealTimers(); }
  });

  it('a combined read request (dataset_ids A,B) is each panel\'s own load', () => {
    beginRequestActivity('/api/reads/compact_all?chrom=chr1&dataset_ids=A,B', { activity: { tag: 'readtrack' } });
    syncActivity('m:reads:A', { label: 'Loading reads…', scope: ['A'], claims: ['@readtrack#A'], requires: ['@readtrack#A'] });
    syncActivity('m:reads:B', { label: 'Loading reads…', scope: ['B'], claims: ['@readtrack#B'], requires: ['@readtrack#B'] });
    expect(visibleActivities(acts(), Date.now() + 1000).map(a => a.id)).toEqual(['m:reads:A', 'm:reads:B']);
  });

  it('hundreds of requests started at once cost one store update', () => {
    let updates = 0;
    const off = useActivityStore.subscribe(() => { updates += 1; });
    const handles = Array.from({ length: 800 }, (_, i) => beginRequestActivity(`/api/reads/compact?dataset_id=d${i % 4}&i=${i}`));
    for (const h of handles.slice(0, 400)) h?.end();
    flushActivities();
    off();
    expect(updates).toBe(1);
    expect(Object.keys(acts())).toHaveLength(400);
  });

  it('a read-load flag with no read request running shows nothing (a hidden panel\'s aborted load)', () => {
    syncActivity('m:reads:A', { label: 'Loading reads…', scope: ['A'], claims: ['/api/reads/compact#A', '/api/read_sets'],
      requires: ['/api/reads/compact#A', '/api/read_sets'] });
    expect(visibleActivities(acts(), Date.now() + 1000)).toEqual([]);
    const h = beginRequestActivity('/api/read_sets', { method: 'POST' });
    expect(visibleActivities(acts(), Date.now() + 1000).map(a => a.id)).toEqual(['m:reads:A']);
    h?.end();
    expect(visibleActivities(acts(), Date.now() + 1000)).toEqual([]);
  });

  it('a failed request ends its activity', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('network'); }));
    await expect(fetchJson('/api/scan_peaks', { method: 'POST', body: '{}' })).rejects.toThrow('network');
    expect(acts()).toEqual({});
  });
});

describe('mirrors (hooks/useActivityMirrors.ts)', () => {
  it('a panel loading reads, a refill pass and a reopen', () => {
    const m = browserMirrors({
      readTrackStatus: {
        A: { loading: true, stale: true, datasetId: 'dsA' } as never, B: { loading: true, stale: false } as never, C: { loading: false } as never,
      },
      clusterRefillRunning: { A: {}, B: { scanned: 1200, total: 24112 } },
      reopeningDatasets: ['demo'],
    });
    expect(m['reads:A']).toMatchObject({ label: 'Loading reads…', scope: ['A'] });
    expect(m['reads:A'].claims).toContain('@readtrack#dsA');
    expect(m['reads:A'].requires).toBeUndefined();
    expect(m['reads:B']).toMatchObject({ label: 'Updating reads…', scope: ['B'] });
    expect(m['reads:C']).toBeUndefined();
    expect(m['refill:A']).toMatchObject({ label: 'Filling from all reads…', scope: ['A'], claims: ['/api/assign_to_clusters'] });
    expect(m['refill:A'].progress).toBeUndefined();
    expect(m['refill:B'].progress).toEqual({ done: 1200, total: 24112, unit: 'reads' });
    expect(m.reopen.label).toBe('Reopening demo…');
  });

  it('full view in place: only the shown panel\'s read load (a hidden panel\'s cut-short load keeps its flag)', () => {
    const m = browserMirrors({ readTrackStatus: { A: { loading: true } as never, B: { loading: true } as never },
      clusterRefillRunning: {}, reopeningDatasets: [], fullViewPanelId: 'pB',
      panels: [{ id: 'pA', datasetId: 'A' }, { id: 'pB', datasetId: 'B' }] as never });
    expect(Object.keys(m)).toEqual(['reads:B']);
  });

  it('the peak scan and a running consensus job', () => {
    expect(liveJobMirrors({ scanning: true, consensus: null }).scan.label).toBe('Scanning peaks…');
    const job = { status: 'running', progress: { completed: 3, total: 10, unit: 'units' } } as never;
    expect(liveJobMirrors({ scanning: false, consensus: job }).consensus).toMatchObject({ label: 'Finding classes…', progress: { done: 3, total: 10, unit: 'units' } });
    expect(liveJobMirrors({ scanning: false, consensus: { status: 'complete' } as never })).toEqual({});
    // A run whose panel stopped following it (no change for a while) leaves the list.
    expect(liveJobMirrors({ scanning: false, consensus: job }, false)).toEqual({});
  });

  it('the Hub scan, association and nucleosome Analyse jobs, with their progress', () => {
    const m = featureJobMirrors({ hub: { status: 'running', progress: { completed: 2, total: 9 } },
      assoc: { status: 'queued' }, nuc: { status: 'complete' } });
    expect(m.hub).toMatchObject({ label: 'Scanning features…', progress: { done: 2, total: 9 } });
    expect(m.assoc.label).toBe('Finding associations…');
    expect(m.nuc).toBeUndefined();
    // A job no poll has changed for a while (its server forgot it: every poll fails) leaves the list.
    expect(featureJobMirrors({ hub: { status: 'running' } }, { hub: false })).toEqual({});
  });
});
