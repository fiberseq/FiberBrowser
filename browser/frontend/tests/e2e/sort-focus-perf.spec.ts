/**
 * Sort speed with hidden clusters (3.1.5): wall-clock from the Sort click to the re-ordered display on a realistic
 * panel (FIBERBROWSER_TEST_SORT_PERF_BAM, a large indexed BAM; region FIBERBROWSER_TEST_SORT_PERF_REGION; reference
 * FIBERBROWSER_TEST_SORT_PERF_FASTA). Skips without them. Logs every request a sort sends.
 */
import { test, expect, startServer, stopServer, type ServerProcess } from './fixtures/server';
import type { Page } from '@playwright/test';
import { mkdtempSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const BAM = process.env.FIBERBROWSER_TEST_SORT_PERF_BAM?.trim();
const FASTA = process.env.FIBERBROWSER_TEST_SORT_PERF_FASTA?.trim();
const REGION = process.env.FIBERBROWSER_TEST_SORT_PERF_REGION?.trim() ?? 'chr3R:6858162-6867132';
const PEAKS = (process.env.FIBERBROWSER_TEST_SORT_PERF_PEAKS?.trim()
  ?? '6864246-6864502,6864666-6864807,6864849-6864947,6865012-6865175,6864527-6864641')
  .split(',').map(s => s.split('-').map(Number));

const st = <T,>(page: Page, fn: (s: any, store: any) => T, arg?: unknown) => page.evaluate(([f, a]) => {
  const store = (window as any).__FIBERBROWSER_STORE__;
  return new Function('s', 'store', 'a', `return (${f})(s, store, a)`)(store.getState(), store, a);
}, [fn.toString(), arg] as const) as Promise<T>;

async function settled(page: Page) {
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 300_000 }).toBe(0);
}
async function sortDone(page: Page) {
  await expect(page.getByTestId('sort-run-button')).not.toHaveAttribute('aria-busy', 'true', { timeout: 300_000 });
  await expect(page.getByTestId('analysis-progress').getByRole('button', { name: 'Stop refinement' })).toHaveCount(0, { timeout: 300_000 });
}
async function choose(page: Page, value: string) {
  if (!await page.locator('[data-testid="toolbar-group-sort"] select').isVisible()) {
    await page.getByTestId('toolbar-group-toggle-sort').click();
  }
  await page.locator('[data-testid="toolbar-group-sort"] select').selectOption(value, { timeout: 10_000 });
}
async function sortModes(page: Page): Promise<string[]> {
  if (!await page.locator('[data-testid="toolbar-group-sort"] select').isVisible()) await page.getByTestId('toolbar-group-toggle-sort').click();
  const values = await page.locator('[data-testid="toolbar-group-sort"] select option').evaluateAll(os => os.map(o => (o as HTMLOptionElement).value));
  return values.filter(v => v.startsWith('occupancy@')).slice(0, 2);
}

let proc: ServerProcess | null = null;
test.afterEach(async () => { if (proc) await stopServer(proc); proc = null; });

/** The panel open at the locus with its peaks; `hold`: the full refinement is never answered (a preview fit). */
async function openLocus(page: Page, hold: boolean) {
  const home = mkdtempSync(path.join(os.tmpdir(), 'fb-sortperf-home-'));
  proc = await startServer(null, Number(process.env.FIBERBROWSER_TEST_PORT ?? 18931), {
    extraArgs: ['--dataset', BAM!, '--fasta', FASTA!], env: { HOME: home }, noTestFasta: true });
  const [chrom, span] = REGION.split(':'); const [start, end] = span.split('-').map(Number);
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
  });
  await page.setViewportSize({ width: 1800, height: 1050 });
  await page.goto(`${proc.baseUrl}/?chrom=${chrom}&start=${start}&end=${end}`);
  await page.waitForFunction(() => !!(window as any).__FIBERBROWSER_STORE__?.getState().datasets.length);
  await st(page, (s, store, a: any) => {
    const rule = { ...s.peakRules[0], id: 'perf', enabled: true, name: 'perf', color: '#167dcd' };
    store.setState({ clusterMethod: 'kmeans', clusterK: 10, clusterPeakMode: 'accessibility',
      selectedPeaks: new Set(a.peaks.map((_: unknown, i: number) => i)), peakRules: [rule],
      peaksByRule: { perf: a.peaks.map(([b, e]: number[], i: number) => ({ start: b, end: e, index: i, layer: 0 })) }, peaksLocked: true });
    s.setViewport(a.chrom, a.start, a.end);
  }, { peaks: PEAKS, chrom, start, end });
  await settled(page);
  const log: Array<{ t: number; url: string; method: string; ms?: number; status?: string }> = [];
  const clock = { t0: Date.now() };
  const short = (u: string) => u.replace(/\?.*/, '').replace(proc!.baseUrl, '') + (u.includes('warm=true') ? ' (warm-up)' : '');
  // The sort warm-ups a landed refill pass sends (3.1.5): when each was sent and answered.
  const warm = { sent: [] as Array<[string, number]>, answered: [] as Array<[string, number]> };
  const warmKind = (r: any) => (r.url().includes('/api/sort_reads') && r.url().includes('warm=true'))
    ? `${r.postDataJSON()?.sort_by}@${r.postDataJSON()?.layer ?? ''}` : null;
  page.on('request', r => { const k = warmKind(r); if (k) warm.sent.push([k, Date.now()]); });
  page.on('requestfinished', r => { const k = warmKind(r); if (k) warm.answered.push([k, Date.now()]); });
  page.on('requestfinished', r => {
    if (!r.url().includes('/api/')) return;
    log.push({ t: Date.now() - clock.t0, url: short(r.url()), method: r.method(), ms: Math.round(r.timing().responseEnd) });
  });
  page.on('requestfailed', r => {
    if (!r.url().includes('/api/')) return;
    log.push({ t: Date.now() - clock.t0, url: short(r.url()), method: r.method(), status: r.failure()?.errorText ?? 'failed' });
  });
  if (hold) {
    let calls = 0;
    await page.route('**/api/cluster_all?*', async route => { calls += 1; if (calls >= 2) return; await route.continue(); });
  }
  const clustered = page.waitForResponse(r => r.url().includes('/api/cluster_all') && r.request().method() === 'POST', { timeout: 600_000 });
  await page.getByTestId('cluster-run-button').click(); await clustered;
  if (hold) await expect(page.getByTestId('analysis-progress')).toContainText('Preview shown', { timeout: 300_000 });
  else await expect(page.getByTestId('analysis-progress').getByRole('button', { name: /Stop/ })).toHaveCount(0, { timeout: 600_000 });
  await settled(page);
  const key = await st(page, s => Object.keys(s.clusterAssignments)[0]);
  const sizes = await st(page, (s, _st, k) => {
    const n: Record<number, number> = {};
    for (const c of Object.values(s.clusterAssignments[k as string]) as number[]) if (c >= 0) n[c] = (n[c] ?? 0) + 1;
    return Object.entries(n).sort((a, b) => b[1] - a[1]).map(([c, m]) => [Number(c), m]);
  }, key);
  console.log('PERF fit', JSON.stringify({ hold, sizes, shown: await st(page, (s, _st, k) => s.activeReadIds[k as string]?.length, key) }));
  const results: any[] = [];
  /** Sort by `mode` and time it; `waitAll`: also wait for the display to settle. */
  const time = async (label: string, mode: string) => {
    await choose(page, mode);
    await page.evaluate(k => {
      const store = (window as any).__FIBERBROWSER_STORE__; const w = window as any;
      w.__sortMarks?.unsub?.();
      const t0 = performance.now(); const marks: any = { t0, shown: [], order: [], assignments: [] };
      let shown = store.getState().activeReadIds[k], order = store.getState().readSortOrder[k], asg = store.getState().clusterAssignments[k];
      marks.unsub = store.subscribe((s: any) => {
        if (s.activeReadIds[k] !== shown) { shown = s.activeReadIds[k]; marks.shown.push(Math.round(performance.now() - t0)); }
        if (s.readSortOrder[k] !== order) { order = s.readSortOrder[k]; marks.order.push(Math.round(performance.now() - t0)); }
        if (s.clusterAssignments[k] !== asg) { asg = s.clusterAssignments[k]; marks.assignments.push(Math.round(performance.now() - t0)); }
      });
      w.__sortMarks = marks;
    }, key);
    let sorts = 0;
    const onResp = (r: any) => { if (r.url().includes('/api/sort_reads') && !r.url().includes('warm=true')) sorts += 1; };
    page.on('response', onResp);
    log.length = 0; clock.t0 = Date.now();
    await page.getByTestId('sort-run-button').click();
    const fired = await expect.poll(() => sorts, { timeout: 120_000, intervals: [50] }).toBeGreaterThan(0).then(() => true, () => false);
    if (fired) { await sortDone(page); await settled(page); }
    const done = Date.now() - clock.t0;
    await page.waitForTimeout(3000);
    page.off('response', onResp);
    const marks = await page.evaluate(() => { const m = (window as any).__sortMarks; m.unsub(); return { shown: m.shown, order: m.order, assignments: m.assignments }; });
    const feedback = await page.getByTestId('run-result-sort-text').allTextContents().catch(() => []);
    const row = { label, mode, fired, done, displayChanges: marks.shown, orderWrites: marks.order, assignmentWrites: marks.assignments, feedback,
      requests: log.map(l => `${l.t}ms ${l.method} ${l.url} (${l.ms ?? l.status}ms)`) };
    results.push(row); console.log('PERF', JSON.stringify(row));
  };
  const focus = (c: number) => st(page, (s, _st, a: any) => s.setClusterFocus(a.key, new Set([a.c])), { key, c });
  const refilled = async () => {
    await expect.poll(() => st(page, (s, _st, k) => !!s.clusterRefillInfo?.[k as string]?.written, key), { timeout: 600_000 }).toBe(true);
    await settled(page); await page.waitForTimeout(2000);
  };
  const summary = () => console.log('PERF_ALL', JSON.stringify(results.map(r => ({ label: r.label, mode: r.mode, fired: r.fired, done: r.done,
    shown: r.displayChanges, order: r.orderWrites, asg: r.assignmentWrites, fb: r.feedback.join(' ').slice(0, 140) }))));
  return { key, sizes: sizes as number[][], time, focus, refilled, summary, warm };
}

test('sort wall-clock (full fit): one cluster focused (refill on / off) and no hidden clusters', async ({ page }) => {
  test.skip(!BAM || !FASTA, 'set FIBERBROWSER_TEST_SORT_PERF_BAM and FIBERBROWSER_TEST_SORT_PERF_FASTA');
  test.skip(!['full', undefined].includes(process.env.FIBERBROWSER_TEST_SORT_PERF_CASE), 'another case asked for');
  test.setTimeout(1_800_000);
  const { sizes, time, focus, refilled, summary } = await openLocus(page, false);
  const modes = await sortModes(page);
  for (const m of modes) await time('no hidden', m);
  await focus(sizes[2][0]); await refilled();
  for (const m of modes) await time('focus refill on', m);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setClusterRefill(false));
  await settled(page); await page.waitForTimeout(2000);
  for (const m of modes) await time('focus refill off', m);
  summary();
});

test('sort wall-clock (preview fit, the owner\'s case): sort during the hide, every mode, largest cluster', async ({ page }) => {
  test.skip(!BAM || !FASTA, 'set FIBERBROWSER_TEST_SORT_PERF_BAM and FIBERBROWSER_TEST_SORT_PERF_FASTA');
  test.skip(!['preview', undefined].includes(process.env.FIBERBROWSER_TEST_SORT_PERF_CASE), 'another case asked for');
  test.setTimeout(2_400_000);
  const { sizes, time, focus, refilled, summary } = await openLocus(page, true);
  const modes = [...await sortModes(page), 'similarity', 'projection'];
  // Sort straight after hiding (the refill pass and the display refetch still running).
  await focus(sizes[0][0]);
  await time('largest, sort during hide', modes[0]);
  await refilled();
  for (const m of modes) await time('largest, refill on', m);
  // The same sorts again (the owner re-sorting): served from the scoped working-set and map caches.
  for (const m of [modes[0], 'projection']) await time('largest, refill on, repeat', m);
  await focus(sizes[sizes.length - 1][0]); await refilled();
  for (const m of modes) await time('smallest, refill on', m);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setClusterRefill(false));
  await settled(page); await page.waitForTimeout(2000);
  for (const m of modes) await time('smallest, refill off', m);
  await focus(sizes[0][0]); await settled(page); await page.waitForTimeout(2000);
  for (const m of modes) await time('largest, refill off', m);
  summary();
});

/** 3.1.5: the first sort after a hide, warmed by the landed pass. FIBERBROWSER_TEST_SORT_PERF_CASE=warm: the user waits
 * until the warm-ups have answered (their time from the pass landing is logged), then sorts (the chosen occupancy
 * layer, then the projection). =immediate: Sort clicked at once after the hide (it waits for the pass), then the
 * projection. A fresh server each case: the largest cluster is cold in both. */
test('first sort after a hide, warmed by the refill pass: after waiting, or at once', async ({ page }) => {
  const mode = process.env.FIBERBROWSER_TEST_SORT_PERF_CASE;
  test.skip(!BAM || !FASTA, 'set FIBERBROWSER_TEST_SORT_PERF_BAM and FIBERBROWSER_TEST_SORT_PERF_FASTA');
  test.skip(mode !== 'warm' && mode !== 'immediate', 'warm / immediate cases only');
  test.setTimeout(2_400_000);
  const { key, sizes, time, focus, summary, warm } = await openLocus(page, true);
  const modes = await sortModes(page);
  await choose(page, modes[0]);
  const t0 = Date.now();
  await focus(sizes[0][0]);
  if (mode === 'immediate') {
    await time('largest, sort at once after the hide', modes[0]);
    await time('largest, projection next', 'projection');
  } else {
    await expect.poll(() => st(page, (s, _st, k) => !!s.clusterRefillInfo?.[k as string]?.written, key), { timeout: 600_000, intervals: [50] }).toBe(true);
    const landed = Date.now();
    // Until the last warm-up (the projection's) has answered.
    await expect.poll(() => warm.answered.some(([k]) => k.startsWith('projection@')), { timeout: 600_000, intervals: [100] }).toBe(true);
    console.log('PERF warm', JSON.stringify({ passMs: landed - t0, warmSentMs: warm.sent.map(([k, t]) => [k, t - landed]),
      warmAnsweredMs: warm.answered.map(([k, t]) => [k, t - landed]) }));
    await settled(page);
    await time('largest, first sort after the warm-up', modes[0]);
    await time('largest, first projection after the warm-up', 'projection');
  }
  summary();
});
