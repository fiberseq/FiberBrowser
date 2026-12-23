/**
 * Δ and q in the Find tables (HUB_32 P5, mock 02), on the demo BAM opened twice (a renamed subset as a second dataset): Find
 * footprint classes in the hub's Footprint classes tab → the class list has one Δ · q column (the second dataset against the
 * first dataset) whose values equal a direct /api/plots/differential call: the same request replayed (every class: q is
 * adjusted across the run's classes), and one class alone for its Δ.
 *
 * Screenshot (1440×900) when FIBERBROWSER_E2E_SHOTS is set: the class list with Δ and q (compare with mock 02).
 */
import { existsSync, mkdtempSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { openHubTab, pinHubFlag } from './fixtures/panelActions';
import { PYTHON } from './fixtures/syntheticData';
import type { Page, Request } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = { chrom: 'chr19', start: 47_515_000, end: 47_515_300 };
const CORES = Number(process.env.FIBERBROWSER_E2E_CORES ?? 2);
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

/**
 * A second dataset from the demo BAM: its reads renamed (Find classes counts each molecule once, so the same molecules
 * may not be in two datasets) and a fixed ~60% of them kept, so the shares differ a little from the first dataset's.
 */
const COPY_SCRIPT = `
import sys, zlib, pysam
src, out = sys.argv[1], sys.argv[2]
kept = 0
with pysam.AlignmentFile(src) as bam, pysam.AlignmentFile(out, 'wb', template=bam) as dst:
    for r in bam.fetch(until_eof=True):
        if zlib.crc32(r.query_name.encode()) % 10 >= 6:
            continue
        r.query_name = 'c2_' + r.query_name
        dst.write(r)
        kept += 1
pysam.index(out)
print(kept)
`;
function demoSubset(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-find-deltaq-'));
  const out = path.join(dir, 'demo_subset.bam');
  const run = spawnSync(PYTHON, ['-c', COPY_SCRIPT, DEMO_FIXTURE.bamPath, out], { encoding: 'utf-8' });
  if (run.status !== 0 || !existsSync(`${out}.bai`)) throw new Error(`could not write the second BAM: ${(run.stderr || run.error?.message || '').trim()}`);
  return out;
}

test('Find classes on two datasets: the class list shows Δ and q equal to a direct Differential call', async ({ server, page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.route('**/api/footprint/consensus/jobs', async route => {
    if (route.request().method() !== 'POST') return route.continue();
    const body = route.request().postDataJSON();
    body.parameters = { ...(body.parameters ?? {}), compute: { ...(body.parameters?.compute ?? {}), cores: CORES } };
    await route.continue({ postData: JSON.stringify(body) });
  });
  const diffRequests: Request[] = [];
  // (matched by path: the page sends its read filters on the URL, Max gap included)
  page.on('request', r => { if (new URL(r.url()).pathname === '/api/plots/differential' && r.method() === 'POST') diffRequests.push(r); });

  const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: demoSubset(), label: 'Demo subset' } })).json();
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
  const [reference, other] = await store(page, s => s.datasets.map((d: any) => d.id as string));
  const input = page.getByTestId('location-search-input');
  await input.fill(`${REGION.chrom}:${REGION.start}-${REGION.end}`);
  await page.getByTestId('location-search-submit').click();
  await expect(input).toHaveValue(`${REGION.chrom}:${REGION.start.toLocaleString()}-${REGION.end.toLocaleString()}`);

  // Find footprint classes in the hub's Footprint classes tab (both datasets).
  await openHubTab(page, 'footprint-analysis');
  const panel = page.getByTestId('consensus-tools');
  await expect(panel).toBeVisible();
  const posted = page.waitForResponse(r => r.url().endsWith('/api/footprint/consensus/jobs') && r.request().method() === 'POST');
  await panel.getByTestId('run-lattice-consensus').click();
  const submitted = await posted;
  expect(submitted.ok(), await submitted.text()).toBe(true);
  const { job_id: jobId } = await submitted.json();
  await expect.poll(async () => {
    const job = await (await page.request.get(`${server.baseUrl}/api/footprint/consensus/jobs/${jobId}`)).json();
    if (job.status === 'failed') throw new Error(JSON.stringify(job));
    return job.status;
  }, { timeout: 300_000, intervals: [1000] }).toBe('complete');

  const classTable = panel.getByTestId('recaller-class-table');
  await expect(classTable).toBeVisible({ timeout: 30_000 });
  const rows = classTable.getByTestId('recaller-row');
  const nRows = await rows.count();
  expect(nRows).toBeGreaterThanOrEqual(2);

  // One Δ · q column (the second dataset against the first dataset), with what Δ and q are in its header's tooltip.
  const heads = classTable.getByTestId('find-delta-q-head');
  await expect(heads).toHaveCount(1);
  await expect(heads.first()).toContainText('Demo subset');
  expect(await heads.first().getAttribute('title')).toMatch(/Δ: the change in share in Demo subset against .+\nq: the Differential engine's FDR-adjusted p/);
  const cells = classTable.locator('[data-testid="find-delta-q"][data-dataset]');
  await expect(cells).toHaveCount(nRows);
  // Computed (each cell a number or "not testable"), not still waiting.
  await expect.poll(() => cells.evaluateAll(els => els.filter(e => (e as HTMLElement).dataset.pending).length), { timeout: 120_000 }).toBe(0);
  expect(await cells.evaluateAll(els => [...new Set(els.map(e => (e as HTMLElement).dataset.dataset))])).toEqual([other]);

  // The page's request: A = the second dataset, B = the first dataset, one feature per class with its refs in each dataset.
  expect(diffRequests.length).toBe(1);
  const body = diffRequests[0].postDataJSON();
  const diffUrl = diffRequests[0].url();
  expect(body.groups.A.datasets).toEqual([other]);
  expect(body.groups.B.datasets).toEqual([reference]);
  expect(body.features).toHaveLength(nRows);

  // A direct call with the same request: every class's Δ and q are the ones shown.
  const direct = await (await page.request.post(diffUrl, { data: body })).json();
  const shown = await rows.evaluateAll(els => els.map(el => {
    const c = el.querySelector<HTMLElement>('[data-testid="find-delta-q"]')!;
    return { family: el.getAttribute('data-family')!, delta: c.dataset.delta ?? null, q: c.dataset.q ?? null, text: c.textContent };
  }));
  const byKey = Object.fromEntries((direct.rows as any[]).map(r => [r.key, r]));
  let compared = 0;
  for (const s of shown) {
    const r = byKey[s.family];
    expect(r, s.family).toBeTruthy();
    if (!r.testable || r.delta == null) { expect(s.text).toBe('—'); continue; }
    expect(Number(s.delta)).toBeCloseTo(r.delta, 12);
    expect(s.q === '' ? null : Number(s.q)).toBe(r.q);
    compared += 1;
  }
  expect(compared).toBeGreaterThan(0);

  // One class alone: its Δ is the one shown (q is adjusted across the run's classes, so it is compared above).
  const one = shown.find(s => byKey[s.family]?.testable && byKey[s.family]?.delta != null)!;
  const single = await (await page.request.post(diffUrl, {
    data: { ...body, features: body.features.filter((f: any) => f.key === one.family) } })).json();
  expect(single.rows).toHaveLength(1);
  expect(Number(one.delta)).toBeCloseTo(single.rows[0].delta, 12);

  // Cached by run id: another tab and back computes nothing again.
  await page.locator('[data-analysis-tab="sets"]').first().click().catch(() => undefined);
  await openHubTab(page, 'footprint-analysis');
  await expect(classTable.getByTestId('find-delta-q-head')).toHaveCount(1);
  expect(diffRequests.length).toBe(1);

  if (SHOTS) {
    await page.keyboard.press('h');
    await page.waitForTimeout(600);
    const ws = page.getByTestId('hub-workspace');
    if (await ws.isVisible().catch(() => false)) await ws.getByTestId('find-delta-q-head').first().scrollIntoViewIfNeeded().catch(() => undefined);
    await page.screenshot({ path: `${SHOTS}/dq_class_table_hub.png`, animations: 'disabled' });
    await page.keyboard.press('Escape');
  }
  expect(errors).toEqual([]);
});
