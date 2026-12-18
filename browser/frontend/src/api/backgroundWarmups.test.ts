/** 3.1.5 integration: the background warm-ups (the sort warm-up after a refill pass, the refill warm-up after a fit)
 * run through the tracker but are never listed in the loading feedback; the real Sort and refill passes are. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defaultActivityLabel, isQuietRequest } from './trackedFetch';
import { currentActivities, resetActivities } from '../stores/activityStore';
import { readIdleToken } from './sharedFetch';
import { readRegionGeneration } from './loadedReadRegion';
import { sortReads } from './readOperations';
import { assignToClusters } from './clustering';

// Each request with the activities listed while it is in flight (the tracker begins one before it calls fetch).
const calls: Array<{ url: string; listed: string[]; idle: boolean }> = [];

beforeEach(() => {
  calls.length = 0;
  resetActivities();
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    calls.push({ url: String(url), listed: Object.values(currentActivities()).map(a => a.label), idle: readIdleToken() !== undefined });
    return Promise.resolve(new Response(JSON.stringify({ results: {} }), { status: 200 }));
  }));
});
afterEach(() => { vi.unstubAllGlobals(); resetActivities(); });

const quiet = (i: number) => calls[i].listed.length === 0;

describe('background warm-ups are quiet', () => {
  it('a sort warm-up (warm=true) is not listed; the Sort request is', async () => {
    await sortReads('chr1', 0, 1000, false, ['d'], 'similarity', { warm: true });
    await sortReads('chr1', 0, 1000, false, ['d'], 'similarity', {});
    expect(calls).toHaveLength(2);
    expect(calls[0].url).toContain('warm=true');
    expect(quiet(0)).toBe(true);
    expect(quiet(1)).toBe(false);
  });

  it('a refill warm-up (publish: false) is not listed; a refill pass is', async () => {
    await assignToClusters('chr1', 0, 1000, [], {}, ['d'], false, 90, 0.5, { publish: false });
    await assignToClusters('chr1', 0, 1000, [], {}, ['d'], false, 90, 0.5, {});
    expect(calls).toHaveLength(2);
    expect(quiet(0)).toBe(true);
    expect(quiet(1)).toBe(false);
  });

  it('the settings poll is quiet; the join and New Window are listed with their own labels', () => {
    expect(isQuietRequest('/api/read_settings', { priority: 'low' })).toBe(true);
    expect(isQuietRequest('/api/read_settings/join', { method: 'POST' })).toBe(false);
    expect(defaultActivityLabel('/api/read_settings/join')).toBe('Applying read filters…');
    expect(isQuietRequest('/api/new-window', { method: 'POST' })).toBe(false);
    expect(defaultActivityLabel('/api/new-window')).toBe('Starting a new window…');
  });

  it('warm-ups are not foreground reads and keep the loaded reads; the Sort and the refill pass are and do not (3.1.5 audit #4)', async () => {
    const g0 = readRegionGeneration();
    await sortReads('chr1', 0, 1000, false, ['d'], 'similarity', { warm: true });
    await assignToClusters('chr1', 0, 1000, [], {}, ['d'], false, 90, 0.5, { publish: false });
    expect(calls.map(c => c.idle)).toEqual([true, true]);
    expect(readRegionGeneration()).toBe(g0);
    await sortReads('chr1', 0, 1000, false, ['d'], 'similarity', {});
    expect(calls[2].idle).toBe(false);
    expect(readRegionGeneration()).not.toBe(g0);
  });
});
