/**
 * Variants › Find as one pooled table (3.2.1 V3, design §2.2, mock 02), in a real browser.
 *
 * - Two aligned datasets (the synthetic SV BAM, tests/make_sv_demo_bam.py, and a renamed ~60% subset of it as a second
 *   dataset): one row per variant with a column per dataset, kind chips with counts (no Differences or Graph bubbles
 *   chip without a lifted dataset or a graph package), Δ and q against the first dataset equal to a direct
 *   /api/plots/differential call, tick → the one selection (and the hub), click → Inspect with the focus. At 1440 and
 *   1280 wide; the screenshots (1440×900) when FIBERBROWSER_E2E_SHOTS is set.
 * - An aligned + lifted pair (the HG002 slice through the e2e environment; skipped without it): the lifted column's
 *   SNP cells say "— (lifted: not scanned)", its insertions carry the lift difference's counts.
 *
 * Runs with the hub on and with FIBERBROWSER_E2E_HUB_FLAG=0 (Show in Hub opens the docked hub panel then).
 */
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { hubFlagOn, openVariantsAt } from './fixtures/panelActions';
import { PYTHON } from './fixtures/syntheticData';

const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const VIEW = { chrom: 'chrSV', start: 8_000, end: 16_000 };
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS?.trim();
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const NATIVE = process.env.FIBERBROWSER_TEST_LIFT_NATIVE ?? '';
const LIFT_READY = [LIFT_BAM, LIFT_MAP, NATIVE].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0';

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

/** A second dataset from the SV BAM: its reads renamed (another sample's molecules) and a fixed ~60% kept. */
const COPY_SCRIPT = `
import sys, zlib, pysam
src, out = sys.argv[1], sys.argv[2]
with pysam.AlignmentFile(src) as bam, pysam.AlignmentFile(out, 'wb', template=bam) as dst:
    for r in bam.fetch(until_eof=True):
        if zlib.crc32(r.query_name.encode()) % 10 >= 6:
            continue
        r.query_name = 'b_' + r.query_name
        dst.write(r)
pysam.index(out)
`;

let SV_BAM = '';
test.use({
  fixtureBam: async ({}, use) => {
    const dir = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v3-find-'));
    SV_BAM = path.join(dir, 'sv_demo.bam');
    execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'make_sv_demo_bam.py'), SV_BAM], { stdio: 'inherit' });
    await use(SV_BAM);
  },
});

function subsetBam(): string {
  const out = path.join(path.dirname(SV_BAM), 'sv_subset.bam');
  const run = spawnSync(PYTHON, ['-c', COPY_SCRIPT, SV_BAM, out], { encoding: 'utf-8' });
  if (run.status !== 0 || !existsSync(`${out}.bai`)) throw new Error(`could not write the second BAM: ${(run.stderr || run.error?.message || '').trim()}`);
  return out;
}

async function open(page: Page, url: string) {
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.removeItem('fiberbrowser_variants_classic');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.goto(url);
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 60_000 }).toBe(2);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 60_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
}

for (const width of [1440, 1280]) {
  test(`Find pools two datasets: kind chips, a column each, Δ / q = the Differential engine, tick → the selection, click → Inspect (${width} px)`, async ({ page, server }) => {
    test.setTimeout(300_000);
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.setViewportSize({ width, height: 900 });
    const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: subsetBam(), label: 'Sample B' } })).json();
    expect(added.success, JSON.stringify(added)).toBe(true);
    const diffRequests: any[] = [];
    const diffUrls: string[] = [];
    // (matched by path: the page sends its read filters on the URL, Max gap included)
    page.on('request', r => { if (new URL(r.url()).pathname === '/api/plots/differential' && r.method() === 'POST') { diffRequests.push(r.postDataJSON()); diffUrls.push(r.url()); } });
    await open(page, `${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`);
    const [first, second] = await store(page, s => s.datasets.map((d: any) => d.id as string));

    await openVariantsAt(page, { tab: 'find' });
    const panel = page.getByTestId('variants-panel');
    const find = page.getByTestId('variants-find');
    await expect(find).toHaveAttribute('data-find-kind', 'all');
    await expect(page.getByTestId('variants-scope')).toContainText('Pooled:');
    // Kind chips: the sources two aligned BAMs have (no lifted dataset, no graph package: no Differences, no Graph bubbles).
    await expect.poll(() => page.locator('[data-variants-kind]').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.variantsKind)))
      .toEqual(['all', 'snps', 'indels', 'svs', 'insertions']);
    await expect(page.locator('[data-variants-kind="svs"]')).toContainText('SVs2', { timeout: 60_000 });
    // A column per dataset, one row per SV (the same SV in both datasets is one row).
    await expect.poll(() => page.getByTestId('variants-find-column').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.dataset))).toEqual([first, second]);
    const ins = page.locator('[data-testid="variants-sv"][data-sv^="I:"]');
    const del = page.locator('[data-testid="variants-sv"][data-sv^="D:"]');
    await expect(ins).toHaveCount(1);
    await expect(del).toHaveCount(1);
    for (const ds of [first, second]) {
      await expect(ins.locator(`[data-testid="variants-find-cell"][data-dataset="${ds}"][data-source="sv"]`)).toContainText('n=');
    }
    await expect(ins.getByTestId('variants-find-seen')).toHaveText(['SV']);

    // Δ and q: one Differential request (the second dataset against the first), the cell = its answer.
    await expect.poll(() => diffRequests.length, { timeout: 120_000 }).toBeGreaterThanOrEqual(1);
    const dq = ins.getByTestId('find-delta-q');
    await expect(dq).toHaveAttribute('data-q', /\d/, { timeout: 120_000 });
    const body = diffRequests[diffRequests.length - 1];
    expect(body.groups.A.datasets).toEqual([second]);
    expect(body.groups.B.datasets).toEqual([first]);
    const insKey = await ins.getAttribute('data-find-row');
    const direct = await (await page.request.post(diffUrls[diffUrls.length - 1], { data: body })).json();
    const want = direct.rows.find((r: any) => r.key === insKey);
    expect(Number(await dq.getAttribute('data-delta'))).toBeCloseTo(want.delta, 9);
    expect(Number(await dq.getAttribute('data-q'))).toBeCloseTo(want.q, 9);

    // The note under the table clears the sticky footer once its scroll container is at the end (never left under it).
    const clear = await page.evaluate(() => {
      const note = document.querySelector('[data-testid="variants-find-note"]') as HTMLElement | null;
      const foot = document.querySelector('[data-testid="variants-find-footer"]') as HTMLElement | null;
      if (!note || !foot) return null;
      let el: HTMLElement | null = note.parentElement;
      while (el && !(el.scrollHeight > el.clientHeight && /(auto|scroll)/.test(getComputedStyle(el).overflowY))) el = el.parentElement;
      if (el) el.scrollTop = el.scrollHeight;
      return { note: note.getBoundingClientRect().bottom, foot: foot.getBoundingClientRect().top, scrolled: Boolean(el) };
    });
    expect(clear, 'the Find note and footer').not.toBeNull();
    expect(clear!.note, JSON.stringify(clear)).toBeLessThanOrEqual(clear!.foot + 0.5);

    // Kind chip: SVs only.
    await page.locator('[data-variants-kind="svs"]').click();
    await expect(page.getByTestId('variants-svs')).toBeVisible();
    await expect(page.locator('[data-find-row]')).toHaveCount(2);
    await page.locator('[data-variants-kind="all"]').click();

    // Tick = select: the one selection (the hub's too); the footer says so.
    await ins.getByTestId('variants-sv-select').check();
    await expect.poll(() => store(page, s => s.selectedFeatures.map((f: any) => [f.kind, f.datasetId, Boolean(f.variantKey)]))).toEqual([['sv', first, true]]);
    await expect(page.getByTestId('variants-selected')).toHaveText('1 selected');
    await expect(panel).toHaveAttribute('data-tab', 'find');
    if (SHOTS && width === 1440) {
      mkdirSync(SHOTS, { recursive: true });
      await page.mouse.move(5, 300);
      await page.screenshot({ path: path.join(SHOTS, 'v3_01_find_pooled.png') });
    }
    // Show in Hub: the hub with this selection (hub off: the docked hub panel).
    await page.getByTestId('variants-to-hub').click();
    if (await hubFlagOn(page)) {
      await expect(page.getByTestId('hub-workspace')).toBeVisible();
      await expect(page.getByTestId('hub-tray')).toBeVisible();
      if (SHOTS && width === 1440) await page.screenshot({ path: path.join(SHOTS, 'v3_04_show_in_hub.png') });
      await page.keyboard.press('Escape');
      await expect(page.getByTestId('hub-workspace')).toHaveCount(0);
    } else {
      await expect.poll(() => store(page, s => s.panels.some((p: any) => p.contentType === 'feature-hub'))).toBe(true);
    }
    expect(await store(page, s => s.selectedFeatures.length)).toBe(1);

    // Click = the focus, at Inspect: the deletion's evidence, the insertion's reads (the lens).
    await openVariantsAt(page, { tab: 'find' });
    await del.getByTestId('variants-sv-name').click();
    await expect(panel).toHaveAttribute('data-tab', 'inspect');
    await expect(panel).toHaveAttribute('data-inspect-view', 'evidence');
    await expect(page.getByTestId('variants-focus')).toContainText('DEL');
    await openVariantsAt(page, { tab: 'find' });
    const lens = page.waitForResponse(r => r.url().includes('/api/insertions/lens') && r.ok());
    await ins.getByTestId('variants-sv-name').click();
    await lens;
    await expect(panel).toHaveAttribute('data-inspect-view', 'reads');
    await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('variants-focus')).toContainText('INS');
    if (SHOTS && width === 1440) { await page.mouse.move(5, 300); await page.screenshot({ path: path.join(SHOTS, 'v3_05_click_inspect.png') }); }
    // A click never changes the selection.
    expect(await store(page, s => s.selectedFeatures.length)).toBe(1);

    // The row menu: Split into panels… (the SV row's shortcut) opens the split dialog.
    await openVariantsAt(page, { tab: 'find' });
    await ins.getByTestId('variants-find-row-menu').click();
    await expect(page.getByTestId('variants-find-menu')).toBeVisible();
    if (SHOTS && width === 1440) await page.screenshot({ path: path.join(SHOTS, 'v3_02_row_menu.png') });
    await page.getByTestId('variants-find-split').click();
    await expect(page.getByTestId('split-panels-open')).toBeEnabled({ timeout: 30_000 });
    await page.keyboard.press('Escape');
    expect(errors).toEqual([]);
  });
}

test('an aligned + lifted pair: the lifted column says "— (lifted: not scanned)" on SNP rows and counts its insertions', async ({ page, server }) => {
  test.skip(!LIFT_READY, 'needs FIBERBROWSER_TEST_LIFT_{BAM,MAP,NATIVE}');
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  // Neutral labels (the files' names are not shown).
  const nat = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: NATIVE, label: 'Sample A · aligned' } })).json();
  expect(nat.success, JSON.stringify(nat)).toBe(true);
  const lifted = await (await page.request.post(`${server.baseUrl}/api/lift/datasets`, { data: { paths: [LIFT_BAM], manifest: LIFT_MAP, label: 'Sample A · lifted' } })).json();
  expect(lifted.success ?? Boolean(lifted.dataset), JSON.stringify(lifted).slice(0, 400)).toBe(true);
  // (The server's own demo dataset is closed: the pair is the pool.)
  const all = (await (await page.request.get(`${server.baseUrl}/api/datasets`)).json());
  const list = (all.datasets ?? all) as Array<{ id: string; label: string }>;
  for (const d of list) if (!/^Sample A/.test(d.label)) await page.request.delete(`${server.baseUrl}/api/datasets/${d.id}`);
  await open(page, `${server.baseUrl}/?chr=chr3&start=128640000&end=128670000`);
  const ids = await store(page, s => s.datasets.map((d: any) => [d.id as string, d.data_type as string]));
  const liftedId = ids.find(([, t]) => t === 'bam_livelift')![0];
  const nativeId = ids.find(([, t]) => t === 'bam')![0];

  await openVariantsAt(page, { tab: 'find' });
  await expect.poll(() => page.locator('[data-variants-kind]').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.variantsKind)), { timeout: 60_000 })
    .toEqual(expect.arrayContaining(['all', 'snps', 'svs', 'insertions', 'differences']));
  await expect.poll(() => page.getByTestId('variants-find-column').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.kind)), { timeout: 60_000 })
    .toEqual(['native', 'lifted']);
  if (SHOTS) {
    mkdirSync(SHOTS, { recursive: true });
    await expect(page.locator('[data-find-row]').first()).toBeVisible({ timeout: 180_000 });
    await page.mouse.move(5, 300);
    await page.screenshot({ path: path.join(SHOTS, 'v3_03_find_aligned_lifted.png') });
  }
  // SNP rows (Auto scans the aligned dataset): the lifted cell says why it has none.
  await page.locator('[data-variants-kind="snps"]').click();
  const snpRow = page.getByTestId('variants-row').first();
  await expect(snpRow).toBeVisible({ timeout: 180_000 });
  await expect(snpRow.locator(`[data-testid="variants-find-cell"][data-dataset="${liftedId}"]`)).toHaveText('— (lifted: not scanned)');
  await expect(snpRow.locator(`[data-testid="variants-find-cell"][data-dataset="${nativeId}"][data-source="snp"]`)).toContainText('n=');
  // Differences: rows seen as a lift difference, the lifted column counted.
  await page.locator('[data-variants-kind="differences"]').click();
  const diffRow = page.locator('[data-find-row]').filter({ has: page.locator('[data-testid="variants-find-seen"][data-seen="diff"]') }).first();
  await expect(diffRow).toBeVisible({ timeout: 120_000 });
  await expect(diffRow.locator(`[data-testid="variants-find-cell"][data-dataset="${liftedId}"]`)).toHaveAttribute('data-source', /diff|graph/, { timeout: 120_000 });
  expect(errors).toEqual([]);
});
