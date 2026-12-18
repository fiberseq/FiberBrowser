/**
 * 3.1.5: the first sort after a refill pass is warmed. Once per landed pass the chosen sort and the projection are
 * sent as warm-ups (one after the other); a newer pass, the clusters shown again or leaving stops the one in progress.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { warmRun } from '../../utils/progressiveAnalysis';
import { landedRefillSignature, noteSortChoice, SORT_WARM_DELAY_MS, SORT_WARM_MAX_MEMBERS, watchRefillLandings, warmSortChoices } from './sortWarm';

function land(requestKey: string, key = 'A', written: Record<string, number> = { a: 0, b: 1, c: 1, d: 1, e: 0 }, focus = [0]) {
  useBrowserStore.setState(s => ({
    clusterAssignments: { ...s.clusterAssignments, [key]: written },
    clusterFocus: { ...s.clusterFocus, [key]: new Set(focus) },
    clusterRefillInfo: { ...s.clusterRefillInfo, [key]: { requestKey, total: Object.keys(written).length, counts: {}, added: 1,
      base: { a: 0, b: 1 }, written } },
  }) as any);
}

describe('sort warm-up after a refill pass', () => {
  let calls: Array<{ sortBy: string; signal: AbortSignal; finish: () => void }>;
  let stop: () => void;
  const warm = (sortBy: string, signal: AbortSignal) => new Promise<void>(resolve => {
    calls.push({ sortBy, signal, finish: resolve });
    signal.addEventListener('abort', () => resolve());
  });

  beforeEach(() => {
    vi.useFakeTimers();
    useBrowserStore.setState({ clusterAssignments: {}, clusterRefillInfo: {}, clusterFocus: {} } as any);
    noteSortChoice('occupancy@fire');
    calls = [];
    stop = watchRefillLandings(warm);
  });
  afterEach(() => {
    stop();
    vi.useRealTimers();
  });

  it('warms the chosen sort, then the projection, once per landed pass', async () => {
    land('pass-1');
    expect(calls).toEqual([]);
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS);
    expect(calls.map(c => c.sortBy)).toEqual(['occupancy@fire']);
    calls[0].finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls.map(c => c.sortBy)).toEqual(['occupancy@fire', 'projection']);
    calls[1].finish();
    // Other store changes, or the same pass written again: nothing more.
    useBrowserStore.setState({ readSortOrder: { A: ['b', 'a'] } } as any);
    land('pass-1');
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS * 4);
    expect(calls).toHaveLength(2);
  });

  it('a newer pass stops the warm-up in progress and warms again', async () => {
    land('pass-1');
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS);
    const first = calls[0];
    land('pass-2');
    expect(first.signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS);
    expect(calls.map(c => c.sortBy)).toEqual(['occupancy@fire', 'occupancy@fire']);
    // The aborted run sends nothing more (no projection for pass 1).
    calls[1].finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls.map(c => c.sortBy)).toEqual(['occupancy@fire', 'occupancy@fire', 'projection']);
    expect(calls[2].signal).toBe(calls[1].signal);
  });

  it('the clusters shown again (no pass live), or leaving, stops it; a pass not yet waited out never starts', async () => {
    land('pass-1');
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS);
    useBrowserStore.setState({ clusterRefillInfo: {} } as any);
    expect(calls[0].signal.aborted).toBe(true);
    land('pass-2');
    stop();
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS * 4);
    expect(calls).toHaveLength(1);
  });

  it('nothing is warmed when the visible members are most of the working set, or too many', async () => {
    land('pass-1', 'A', { a: 0, b: 0, c: 0, d: 1 }, [0]);           // 3 of 4 visible
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS * 4);
    expect(calls).toEqual([]);
    const many: Record<string, number> = {};
    for (let i = 0; i < 100_000; i++) many[`r${i}`] = i < SORT_WARM_MAX_MEMBERS + 1 ? 0 : 1;
    land('pass-2', 'A', many, [0]);                                // under half, but over the cap
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS * 4);
    expect(calls).toEqual([]);
    const owner: Record<string, number> = {};
    for (let i = 0; i < 100_000; i++) owner[`r${i}`] = i < 28_000 ? 0 : 1;
    land('pass-3', 'A', owner, [0]);                               // the owner's largest cluster: warmed
    await vi.advanceTimersByTimeAsync(SORT_WARM_DELAY_MS);
    expect(calls.map(c => c.sortBy)).toEqual(['occupancy@fire']);
  });

  it('a pass whose labels were replaced since is not live', () => {
    land('pass-1');
    expect(landedRefillSignature(useBrowserStore.getState())).not.toBe('');
    useBrowserStore.setState({ clusterAssignments: { A: { a: 1 } } } as any);
    expect(landedRefillSignature(useBrowserStore.getState())).toBe('');
  });
});

describe('what is warmed', () => {
  it('plain sorts and the projection; never rules, sort rules or feature membership', () => {
    expect(warmSortChoices('occupancy@nuc')).toEqual(['occupancy@nuc', 'projection']);
    expect(warmSortChoices('fp_count')).toEqual(['fp_count', 'projection']);
    expect(warmSortChoices('projection')).toEqual(['projection']);
    expect(warmSortChoices('similarity')).toEqual(['projection']);
    expect(warmSortChoices('rule:abc')).toEqual(['projection']);
    expect(warmSortChoices('analysis_sort_rule:x')).toEqual(['projection']);
    expect(warmSortChoices('features')).toEqual(['projection']);
    expect(warmSortChoices(null)).toEqual(['projection']);
  });

  it("a warm-up's run takes no turn and commits nothing", () => {
    const c = new AbortController();
    const run = warmRun(c.signal);
    let applied = false;
    expect(run.current()).toBe(true);
    expect(run.commit(() => { applied = true; })).toBe(false);
    expect(applied).toBe(false);
    c.abort();
    expect(run.current()).toBe(false);
  });
});
