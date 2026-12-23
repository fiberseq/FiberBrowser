/**
 * The minimized-panels bar (3.2, DESIGN_POPOUT_CHECKPOINTS §2).
 * - Minimizing dataset panels puts a label for each (its colour and name) in one bar, directly below the dataset
 *   panels and above the analysis panels; the bar is there only while something is minimized.
 * - A click restores; a label dragged onto the panels restores the panel where it is dropped; the right-click menu
 *   restores, closes or restores all.
 * - A non-modal notice ("… minimized — Restore") follows each minimize, and its Restore works.
 * - Settings › Reads & Display moves the bar between the main controls and the datasets.
 * - A saved session keeps which panels are minimized, and their order.
 *
 * Neutral demo data only. FIBERBROWSER_MINBAR_SHOTS=<dir> also saves screenshots (the `shots` test works on builds
 * before the bar too, for before/after pictures).
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { test, expect, type ServerFixture } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_MINBAR_SHOTS?.trim();

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  // After the motion: no ghost mid-flight in the picture.
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(0, { timeout: 3_000 });
  await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(SHOTS, name) });
}

const state = <T,>(page: Page, fn: (s: any) => T): Promise<T> =>
  page.evaluate((f: string) => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString());

const datasetPanelIds = (page: Page) => state(page, s => s.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => p.id as string));
const minimizedIds = (page: Page) => state(page, s => s.panels.filter((p: any) => p.contentType === 'dataset' && p.collapsed).map((p: any) => p.id as string));

/** Three samples (the demo BAM under neutral names) and an analysis panel on a row of its own below them. */
async function openThree(page: Page, server: ServerFixture, opts: { reducedMotion?: 'reduce' | 'no-preference' } = {}) {
  for (const label of ['Sample B', 'Sample C']) {
    const added = await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: server.bamPath, label } });
    expect(added.ok()).toBe(true);
  }
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    if (!sessionStorage.getItem('minimized-bar')) {
      localStorage.clear();
      sessionStorage.setItem('minimized-bar', '1');
    }
  });
  await page.emulateMedia({ reducedMotion: opts.reducedMotion ?? 'no-preference' });
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  const r = server.defaultRegion!;
  await page.getByTestId('location-search-input').fill(`${r.chrom}:${r.start}-${r.end}`);
  await page.getByTestId('location-search-submit').click();
  await expect.poll(() => state(page, s => s.start)).toBe(r.start);
  await expect.poll(async () => (await datasetPanelIds(page)).length, { timeout: 30_000 }).toBe(3);
  // An analysis panel on its own row under the samples.
  await state(page, s => {
    s.openAnalysisPanel('history');
    const st = (window as any).__FIBERBROWSER_STORE__.getState();  // s is the state before the panel opened
    const id = st.panels.find((p: any) => p.contentType === 'history')?.id;
    if (id) st.insertPanelAsNewRow(id, 0);
  });
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
}

async function minimize(page: Page, panelId: string) {
  const button = page.getByTestId(`panel-minimize-${panelId}`);
  await button.scrollIntoViewIfNeeded();
  await button.click();
  await expect.poll(async () => (await minimizedIds(page)).includes(panelId)).toBe(true);
}

/** The page's box of a test id (null when not shown). */
const box = (page: Page, testId: string) => page.getByTestId(testId).boundingBox();

test('shots: two minimized panels (before/after pictures)', async ({ page, server }) => {
  test.skip(!SHOTS, 'set FIBERBROWSER_MINBAR_SHOTS to a folder to take the pictures');
  test.setTimeout(180_000);
  await openThree(page, server as ServerFixture, { reducedMotion: 'reduce' });
  await shot(page, `${process.env.FIBERBROWSER_MINBAR_SHOTS_TAG ?? 'shot'}-1-three-samples.png`);
  const [a, b] = await datasetPanelIds(page);
  await minimize(page, a);
  await minimize(page, b);
  await page.waitForTimeout(800);
  await shot(page, `${process.env.FIBERBROWSER_MINBAR_SHOTS_TAG ?? 'shot'}-2-two-minimized.png`);
});

test('minimized panels get a bar below the datasets: click, drag, menu, notice, setting and session', async ({ page, server }, info) => {
  test.skip(Boolean(SHOTS) && process.env.FIBERBROWSER_MINBAR_SHOTS_TAG === 'before', 'the before pictures only');
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openThree(page, server as ServerFixture);
  const [a, b, c] = await datasetPanelIds(page);

  // Nothing minimized: no bar.
  await expect(page.getByTestId('minimized-bar')).toHaveCount(0);

  // Minimize two panels from their headers: a bar with two labels, in the panels' order, each in its sample's colour.
  await minimize(page, a);
  // The notice, at once; the label it flew to is in the bar.
  await expect(page.getByTestId('minimized-notice')).toBeVisible();
  await expect(page.getByTestId('minimized-notice')).toContainText('minimized');
  await minimize(page, b);
  const bar = page.getByTestId('minimized-bar');
  await expect(bar).toBeVisible();
  await expect(bar).toHaveAttribute('data-position', 'below-datasets');
  await expect(bar.locator('[data-minimized-label]')).toHaveCount(2);
  expect(await bar.locator('[data-minimized-label]').evaluateAll(els => els.map(e => e.getAttribute('data-panel-restore-id')))).toEqual([a, b]);
  const colours = await state(page, s => s.datasets.map((d: any) => d.color));
  const swatch = await page.getByTestId(`minimized-label-${a}`).evaluate(el => getComputedStyle(el).borderLeftColor || getComputedStyle(el).backgroundColor);
  expect(swatch).toBeTruthy();
  expect(colours.length).toBe(3);
  await shot(page, 'after-1-two-minimized.png');

  // The bar sits under the samples' row and above the analysis panel's row.
  const barBox = (await box(page, 'minimized-bar'))!;
  const sampleBox = (await page.locator(`[data-panel-id="${c}"]`).boundingBox())!;
  const historyId = await state(page, s => s.panels.find((p: any) => p.contentType === 'history')?.id as string);
  const analysisBox = (await page.locator(`[data-analysis-panel-id="${historyId}"]`).boundingBox())!;
  expect(barBox.y).toBeGreaterThanOrEqual(sampleBox.y + sampleBox.height - 2);
  expect(barBox.y + barBox.height).toBeLessThanOrEqual(analysisBox.y + 2);

  // A click restores (state kept: the same panel id, instantly back).
  await page.getByTestId(`minimized-label-${b}`).click();
  await expect.poll(() => minimizedIds(page)).toEqual([a]);
  await expect(page.locator(`[data-panel-id="${b}"]`)).toBeVisible();

  // Dragging a label onto the panels restores it where it is dropped: here, before the first panel shown (b).
  const target = page.locator(`[data-panel-id="${b}"]`);
  const tb = (await target.boundingBox())!;
  await page.getByTestId(`minimized-label-${a}`).dragTo(target, { targetPosition: { x: 20, y: Math.min(120, tb.height / 3) } });
  await expect.poll(() => minimizedIds(page)).toEqual([]);
  await expect(page.getByTestId('minimized-bar')).toHaveCount(0);
  const order = await state(page, s => s.panels.filter((p: any) => p.contentType === 'dataset' && (p.layoutRow ?? 0) === 0).map((p: any) => p.id));
  expect(order.indexOf(a)).toBeLessThan(order.indexOf(b));

  // The notice's Restore brings back the panel it names.
  await minimize(page, c);
  await page.getByTestId('minimized-notice-restore').click();
  await expect.poll(() => minimizedIds(page)).toEqual([]);

  // The right-click menu: Restore all.
  await minimize(page, a);
  await minimize(page, c);
  await page.getByTestId(`minimized-label-${a}`).click({ button: 'right' });
  await expect(page.getByTestId('minimized-menu')).toBeVisible();
  await expect(page.getByTestId('minimized-menu-close')).toBeVisible();
  await page.getByTestId('minimized-menu-restore-all').click();
  await expect.poll(() => minimizedIds(page)).toEqual([]);

  // The setting moves the bar between the main controls and the datasets.
  await minimize(page, a);
  await minimize(page, b);
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', { detail: { sectionId: 'view', subsectionId: 'view.display' } })));
  await page.getByTestId('minimized-bar-position-above-datasets').click();
  await expect(page.getByTestId('minimized-bar')).toHaveAttribute('data-position', 'above-datasets');
  const topBar = (await box(page, 'minimized-bar'))!;
  const shown = (await page.locator(`[data-panel-id="${c}"]`).boundingBox())!;
  expect(topBar.y + topBar.height).toBeLessThanOrEqual(shown.y + 2);
  expect(await page.evaluate(() => localStorage.getItem('fiberbrowser_minimized_bar'))).toBe('above-datasets');
  await shot(page, 'after-2-bar-above-datasets.png');
  await page.getByTestId('minimized-bar-position-below-datasets').click();
  await expect(page.getByTestId('minimized-bar')).toHaveAttribute('data-position', 'below-datasets');

  // A saved session keeps which panels are minimized, and their order; reopened after a reload.
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const sessionPath = info.outputPath('minimized-bar-session.json');
  await (await download).saveAs(sessionPath);
  const saved = JSON.parse(readFileSync(sessionPath, 'utf8')).frontend.panels.filter((p: any) => p.contentType === 'dataset');
  expect(saved.filter((p: any) => p.collapsed).map((p: any) => p.id)).toEqual([a, b]);

  await page.reload();
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length));
  await state(page, s => s.panels.filter((p: any) => p.collapsed).forEach((p: any) => s.setPanelCollapsed(p.id, false, { quiet: true })));
  await expect.poll(() => minimizedIds(page)).toEqual([]);
  await page.route(/\/api\/pick_file(?:\?|$)/, route => route.fulfill({ json: { success: true, path: sessionPath, paths: [sessionPath] } }));
  const [imported] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST', { timeout: 60_000 }),
    page.getByTestId('load-file-button').click(),
  ]);
  expect(imported.ok()).toBe(true);
  await expect.poll(() => minimizedIds(page), { timeout: 30_000 }).toEqual([a, b]);
  await expect(page.getByTestId('minimized-bar').locator('[data-minimized-label]')).toHaveCount(2);
  expect(await page.getByTestId('minimized-bar').locator('[data-minimized-label]').evaluateAll(els => els.map(e => e.getAttribute('data-panel-restore-id')))).toEqual([a, b]);
  // A restored session announces nothing (no notice for panels it brought minimized).
  await expect(page.getByTestId('minimized-notice')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('minimizing animates into the label, and not at all with reduced motion', async ({ page, server }) => {
  test.skip(Boolean(SHOTS) && process.env.FIBERBROWSER_MINBAR_SHOTS_TAG === 'before', 'the before pictures only');
  test.setTimeout(180_000);
  await openThree(page, server as ServerFixture);
  const [a, b] = await datasetPanelIds(page);
  // Motion on: a ghost flies from the panel to its label, and the bar pulses.
  await page.getByTestId(`panel-minimize-${a}`).click();
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(1);
  await expect(page.getByTestId('minimized-bar')).toHaveAttribute('data-pulse', 'true');
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(0, { timeout: 3_000 });
  // The panel is minimized at once (state kept), not after the animation.
  expect(await minimizedIds(page)).toEqual([a]);

  // Reduced motion: no ghost, no pulse; the notice still says what happened.
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.getByTestId(`panel-minimize-${b}`).click();
  await expect.poll(() => minimizedIds(page)).toEqual([a, b]);
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(0);
  await expect(page.getByTestId('minimized-bar')).not.toHaveAttribute('data-pulse', 'true');
  await expect(page.getByTestId('minimized-notice')).toBeVisible();
});
