/**
 * The hub's Compare tabs (HUB_32 P5), full window, on the demo BAM opened twice (a copy as a second dataset):
 *
 *   select three classes (peak rows in the hub: hits with per-read states) → Combinations: each row's count equals the
 *   combinations of the hub's per-read states (/api/features/states), dataset by dataset → Associate: Run all pairs
 *   fills the pair matrix beside the builder → Differential on the two datasets (features default to the selection;
 *   the copy carries the same reads, so nothing is called) → Quantify by selection: the card's shares equal the
 *   Combinations shares to 1e-6, then every combination gives one group per Combinations row.
 *
 * Screenshots (1440×900) when FIBERBROWSER_E2E_SHOTS is set: the mocks' Combinations + Associate (05) and Quantify (06).
 */
import { copyFileSync, existsSync, mkdtempSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { pinHubFlag } from './fixtures/panelActions';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, name: string) => {
  if (!SHOTS) return;
  // (the Associate tab polls its jobs, so the network is never idle there: a bounded wait)
  await page.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => undefined);
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' });
};
const t0 = Date.now();
const step = (name: string) => console.log(`[hub-compare] ${name} at ${((Date.now() - t0) / 1000).toFixed(0)} s`);
const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

/** The demo BAM copied (with its index) into a scratch folder: a second dataset with the same reads. */
function demoCopy(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-hub-compare-'));
  const out = path.join(dir, 'demo_copy.bam');
  copyFileSync(DEMO_FIXTURE.bamPath, out);
  for (const ext of ['.bai', '.csi']) if (existsSync(DEMO_FIXTURE.bamPath + ext)) copyFileSync(DEMO_FIXTURE.bamPath + ext, out + ext);
  const bai = DEMO_FIXTURE.bamPath.replace(/\.bam$/, '.bai');
  if (existsSync(bai)) copyFileSync(bai, out.replace(/\.bam$/, '.bai'));
  return out;
}

test('Compare tabs: Combinations = the hub states, Associate, Differential on two datasets, Quantify by selection = Combinations', async ({ server, page }) => {
  test.setTimeout(900_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: demoCopy(), label: 'Demo copy' } })).json();
  expect(added.success, JSON.stringify(added)).toBe(true);
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 60_000 }).toBe(2);
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 180_000 }).toBe(0);
  await page.evaluate(() => { if ((window as any).__FIBERBROWSER_STORE__.getState().getAllPeaks().length < 3) (window as any).fiberbrowserCommand?.('scan-peaks'); });
  await expect.poll(() => store(page, s => s.getAllPeaks().length), { timeout: 90_000 }).toBeGreaterThan(2);
  const ds = await store(page, s => s.datasets.map((d: any) => d.id as string));

  // 1. Three classes: peak rows in the hub's All feature sets (a plain click, then shift-clicks).
  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  await hub.getByTestId('hub-nav-sets').click();
  const peakRows = hub.locator('[data-testid="hub-row"][data-type="peaks.peak"]');
  await expect(peakRows.nth(2)).toBeVisible({ timeout: 90_000 });
  await peakRows.nth(0).click();
  await peakRows.nth(1).click({ modifiers: ['Shift'] });
  await peakRows.nth(2).click({ modifiers: ['Shift'] });
  await expect(hub.getByTestId('hub-tray').getByTestId('hub-tray-count')).toHaveText('3 classes');

  step('combinations');
  // 2. Combinations: each row = the combinations of the per-read states the hub reads (/api/features/states).
  await hub.getByTestId('hub-nav-combos').click();
  const table = hub.getByTestId('hub-combos-table');
  await expect(table).toBeVisible({ timeout: 90_000 });
  const states = await page.evaluate(async () => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const features = s.selectedFeatures.map((f: any) => ({ kind: f.kind, source: f.source, id: f.id, ...(f.hubHit?.stateSpec ? { hub_hit: f.hubHit } : {}) }));
    const r = await fetch('/api/features/states', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ features }) });
    return (await r.json()).by_dataset as Record<string, Record<string, string>>;
  });
  const fromStates: Record<string, Record<string, number>> = {};
  for (const [d, reads] of Object.entries(states)) {
    for (const s of Object.values(reads)) if (!s.includes('.')) (fromStates[d] ??= {})[s] = (fromStates[d]?.[s] ?? 0) + 1;
  }
  const rows = await hub.getByTestId('hub-combo-row').evaluateAll(els => els.map(e => ({
    key: (e as HTMLElement).dataset.key!,
    counts: Object.fromEntries([...e.querySelectorAll<HTMLElement>('[data-testid="hub-combo-count"]')].map(c => [c.dataset.dataset!, Number(c.textContent!.replace(/,/g, ''))])),
  })));
  expect(rows.length).toBeGreaterThan(1);
  for (const r of rows) for (const d of ds) expect(r.counts[d] ?? 0, `${r.key} in ${d}`).toBe(fromStates[d]?.[r.key] ?? 0);
  await expect(hub.getByTestId('hub-pair-matrix-card')).toBeVisible();
  await expect(hub.getByTestId('hub-combos-not-covered-separate')).toHaveAttribute('aria-pressed', 'true');
  await shot(page, 'p5_combinations');

  step('associate');
  // 3. Associate: the matrix beside the builder; Run all pairs fills it (FiberHMM's M1 on the server).
  await hub.getByTestId('hub-nav-assoc').click();
  await expect(hub.getByTestId('hub-assoc-layout')).toHaveAttribute('data-wide', 'true');
  const matrix = hub.getByTestId('hub-assoc-matrix');
  await expect(matrix.getByTestId('hub-pair-matrix-cell')).toHaveCount(6);
  await matrix.getByTestId('hub-pair-matrix-run').click();
  step('run clicked');
  await expect.poll(async () => (await matrix.getByTestId('hub-pair-matrix-cell').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.status))).every(s => s !== 'pending')
    || await matrix.getByTestId('hub-pair-matrix-notice').count() > 0, { timeout: 600_000, intervals: [2000] }).toBe(true);
  step('pairs done');
  const notice = (await matrix.getByTestId('hub-pair-matrix-notice').count()) ? await matrix.getByTestId('hub-pair-matrix-notice').textContent() : null;
  test.info().annotations.push({ type: 'associate', description: notice ?? 'every pair ran' });
  await shot(page, 'p5_associate');

  step('differential');
  // 4. Differential on the two datasets: features = the selection by default; the copy has the same reads, so
  //    nothing differs (a null comparison: 0 called).
  await hub.getByTestId('hub-nav-differential').click();
  await expect(hub.getByTestId('hub-diff')).toHaveAttribute('data-features', 'hub-selection');
  await expect(hub.getByTestId('hub-diff-features-hub-selection')).toHaveAttribute('aria-pressed', 'true');
  await expect(hub.getByTestId('hub-diff-group-dataset')).toHaveAttribute('aria-pressed', 'true');
  const diff = hub.getByTestId('plots-diff-plot');
  await expect(diff).toHaveAttribute('data-state', 'current', { timeout: 180_000 });
  expect(Number(await diff.getAttribute('data-features'))).toBe(3);
  expect(Number(await diff.getAttribute('data-tested'))).toBeGreaterThan(0);
  expect(Number(await diff.getAttribute('data-up')) + Number(await diff.getAttribute('data-down'))).toBe(0);
  await hub.getByTestId('hub-diff-keep').click();
  await expect(hub.getByTestId('hub-diff-kept')).toBeVisible();
  await shot(page, 'p5_differential');

  step('quantify');
  // 5. Quantify by selection: groups = the first class's carriers vs non-carriers per dataset; each other class's
  //    share in a group equals the Combinations rows (count with both / count with the grouped class), to 1e-6.
  await hub.getByTestId('hub-nav-quantify').click();
  await hub.getByTestId('hub-quant-compare-selection').click();
  await expect(hub.getByTestId('hub-quant')).toHaveAttribute('data-comparison', 'selection');
  const card = hub.getByTestId('hub-quant-card');
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 180_000 });
  const cells = async () => JSON.parse((await card.getByTestId('quant-shown').getAttribute('data-cells')) ?? '[]') as Array<{ measure: string; group: string; value: number | null; n: number; k: number }>;
  const got = await cells();
  const measures = [...new Set(got.map(c => c.measure))];
  expect(measures).toHaveLength(2);
  for (const d of ds) {
    for (const st of ['1', '0']) {
      const inGroup = rows.filter(r => r.key[0] === st);
      const n = inGroup.reduce((a, r) => a + (r.counts[d] ?? 0), 0);
      measures.forEach((m, mi) => {
        const ci = mi + 1;
        const k = inGroup.filter(r => r.key[ci] === '1').reduce((a, r) => a + (r.counts[d] ?? 0), 0);
        const cell = got.find(c => c.group === `sel:${st}|${d}` && c.measure === m)!;
        expect(cell, `${m} in sel:${st}|${d}`).toBeTruthy();
        expect(cell.n).toBe(n);
        if (n) expect(Math.abs(cell.value! - k / n)).toBeLessThan(1e-6);
      });
    }
  }
  await shot(page, 'p5_quantify');
  // A bar → its reads (cellReads): the panel filter shows them, the chip undoes it.
  await card.getByTestId('quant-show-table').click();
  await card.getByTestId('quant-row').first().click();
  await expect(card.getByTestId('quant-link-chip')).toBeVisible();
  await card.getByTestId('quant-link-undo').click();
  await card.getByTestId('quant-show-bar').click();

  step('every combination');
  // Every combination: one group per Combinations row (+ Not covered), per dataset.
  await hub.getByTestId('hub-quant-group-by').selectOption('*');
  await expect.poll(async () => new Set((await cells()).map(c => c.group.split('|')[0])).size, { timeout: 120_000 }).toBeGreaterThanOrEqual(rows.length);
  await expect.poll(() => store(page, s => JSON.stringify(s.windowQuant.spec.selectionGroupBy))).toBe('["*"]');
  expect(errors).toEqual([]);
});

// ------------------------------------------------------------------ State rules states in Compare (P5 × P5b)
const STATE_GENES = [
  { id: 'GENEP', name: 'GENEP', chrom: 'chr19', start: 47_515_400, end: 47_517_400, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GENEM', name: 'GENEM', chrom: 'chr19', start: 47_515_000, end: 47_517_900, strand: '-', biotype: 'protein_coding', exons: [] },
];

test('State rules states: Associate on two states, Differential with the state features across two datasets', async ({ server, page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: demoCopy(), label: 'Demo copy' } })).json();
  expect(added.success, JSON.stringify(added)).toBe(true);
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 60_000 }).toBe(2);
  const ds = await store(page, s => s.datasets.map((d: any) => d.id as string));
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 180_000 }).toBe(0);
  // Two neutral genes in the loaded annotation (anchors = their TSSs), as hub-state-rules.spec does.
  const addGenes = () => page.evaluate(genes => (window as any).__FIBERBROWSER_STORE__.getState().setGenes(genes), STATE_GENES);
  await addGenes();
  await page.waitForTimeout(1500);
  if ((await store(page, s => s.genes.length)) !== 2) await addGenes();
  await expect.poll(() => store(page, s => s.genes.length)).toBe(2);

  // Label with the built-in illustrative rules (both datasets).
  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await hub.getByTestId('hub-nav-state-rules').click();
  const tab = hub.getByTestId('hub-tab-state-rules');
  await expect(tab.getByTestId('sr-anchors')).toContainText('2 genes in view');
  await tab.getByTestId('sr-run').click();
  await expect(tab.getByTestId('sr-result-row').first()).toBeVisible({ timeout: 180_000 });
  const run = await store(page, s => ({ datasets: s.stateRules.lastRun.datasets as string[], anchors: (s.stateRules.lastRun.anchors as Array<{ id: string }>).map(a => a.id) }));
  expect([...run.datasets].sort()).toEqual([...ds].sort());
  const tss = run.anchors.filter(a => a.startsWith('tss'));
  expect(tss.length).toBe(2);
  // One state at each TSS (2.5 kb apart: no overlap, so FiberHMM's assoc tests the pair).
  for (const a of tss) await tab.locator(`[data-testid="sr-result-row"][data-anchor="${a}"][data-state="promoter_bound"]`).getByTestId('sr-select').click();
  await expect.poll(() => store(page, s => s.selectedFeatures.filter((f: any) => f.kind === 'state-rule').length)).toBe(2);
  step('states selected');

  // Associate: the pair matrix runs M1 on the two states; the pair is tested (or says why not), with sane numbers.
  await hub.getByTestId('hub-nav-assoc').click();
  const matrix = hub.getByTestId('hub-assoc-matrix');
  await expect(matrix.getByTestId('hub-pair-matrix-cell')).toHaveCount(2);
  await matrix.getByTestId('hub-pair-matrix-run').click();
  await expect.poll(async () => (await matrix.getByTestId('hub-pair-matrix-cell').first().getAttribute('data-status')) !== 'pending'
    || await matrix.getByTestId('hub-pair-matrix-notice').count() > 0, { timeout: 300_000, intervals: [2000] }).toBe(true);
  expect(await matrix.getByTestId('hub-pair-matrix-notice').count(), 'no error notice').toBe(0);
  const runs = await store(page, s => s.featureHub.assocRuns.map((r: any) => ({ status: r.status, rows: r.result?.anchors ?? [] })));
  expect(runs.length).toBeGreaterThan(0);
  expect(runs[runs.length - 1].status).toBe('complete');
  const status = await matrix.getByTestId('hub-pair-matrix-cell').first().getAttribute('data-status');
  expect(['ok', 'no-contrast', 'few']).toContain(status);
  for (const row of runs[runs.length - 1].rows as Array<{ n?: number; estimate?: number | null; q?: number | null }>) {
    if (row.n != null) expect(row.n).toBeGreaterThan(0);
    if (row.estimate != null) expect(row.estimate).toBeGreaterThan(0);
    if (row.q != null) expect(row.q >= 0 && row.q <= 1).toBe(true);
  }
  test.info().annotations.push({ type: 'state associate', description: `pair status ${status}` });
  step('state associate done');

  // Differential: the two state features (the selection) across the two datasets. The copy carries the same reads:
  // every tested state has the same share on both sides, and nothing is called.
  await hub.getByTestId('hub-nav-differential').click();
  await expect(hub.getByTestId('hub-diff')).toHaveAttribute('data-features', 'hub-selection');
  const diff = hub.getByTestId('plots-diff-plot');
  await expect(diff).toHaveAttribute('data-state', 'current', { timeout: 180_000 });
  expect(Number(await diff.getAttribute('data-features'))).toBe(2);
  expect(Number(await diff.getAttribute('data-tested'))).toBe(2);
  expect(Number(await diff.getAttribute('data-up')) + Number(await diff.getAttribute('data-down'))).toBe(0);
  const fracs = await hub.getByTestId('plots-diff-row').evaluateAll(rows => rows.map(r => [...r.querySelectorAll('td')].map(td => td.textContent ?? '')));
  expect(fracs.length).toBe(2);
  await shot(page, 'p5_state_rules_differential');
  step('state differential done');
  expect(errors).toEqual([]);
});
