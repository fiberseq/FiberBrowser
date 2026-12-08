/**
 * Quantify window as an analysis panel and a clean main view (3.1.2), on the tracked NAPA demo BAM:
 *
 *   the main view has no metaprofile controls by default → the rail tile opens the Quantify window panel (header, ×)
 *   → picking several measures never changes the panel's size → the relative axis is turned on from the panel and
 *   takes its own band under the metaprofile: the plot keeps its box, the band does not intersect it, the reads move
 *   down by the band → the switch takes it off again → × closes the panel (no armed Select window left), and the
 *   rail tile reopens it with its last inputs → a figure export (SVG) draws the band under the metaprofile.
 */
import { test, expect, panelButton } from './fixtures/server';
import type { Page } from '@playwright/test';
import type { ServerFixture } from './fixtures/server';
import { readFileSync } from 'node:fs';
import { clickPanelAction } from './fixtures/panelActions';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;

const getState = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function openAt(page: Page, server: ServerFixture) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
  });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  const r = server.defaultRegion!;
  const reads = page.waitForResponse(res => res.url().includes('/api/reads/compact'), { timeout: 45_000 }).catch(() => null);
  await page.getByTestId('location-search-input').fill(`${r.chrom}:${r.start}-${r.end}`);
  await page.getByTestId('location-search-submit').click();
  await reads;
  await page.waitForTimeout(1500);
}

const box = async (page: Page, selector: string) => (await page.locator(selector).first().boundingBox())!;
const PANEL = '[data-analysis-panel-id="panel-quantify-window"]';
const PLOT = '[data-testid^="composite-track-canvas-__default_metaprofile__"]';
const READS = '[data-track-type="reads"]';

test('Quantify window is a panel of stable size; the relative axis has its own band under the metaprofile', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server);

  // 1. Clean by default: the metaprofile row has no controls, no axis, no window band; no panel.
  await expect(page.locator(PLOT)).toBeVisible({ timeout: 30_000 });
  for (const id of ['quant-track-tools', 'quant-track-window-bar', 'quant-track-axis', 'quant-track-band-capture', 'quant-host']) {
    await expect(page.getByTestId(id)).toHaveCount(0);
  }
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_main_clean.png` });

  // 2. The rail tile opens the panel: its header with ×, the amber landmark.
  await panelButton(page, 'quantify-window').first().click();
  const header = page.getByTestId('analysis-panel-header-quantify-window');
  await expect(header).toContainText('Quantify window');
  await expect(header.getByRole('button', { name: 'Close panel' })).toBeVisible();
  expect(await getState(page, s => s.windowQuant.openIn)).toBe('track');
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow({ chrom: 'chr19', from: 47_515_800, to: 47_516_500 }));

  // 3. Several measures picked one by one: the panel's box never changes (the body scrolls).
  const panel0 = await box(page, PANEL);
  await page.getByTestId('quant-measures-button').click();
  const items = page.locator('[data-testid="quant-measure-item"][data-available="true"] input[type=checkbox]');
  const n = Math.min(4, await items.count());
  expect(n).toBeGreaterThanOrEqual(2);
  for (let i = 0; i < n; i++) {
    await items.nth(i).check();
    await page.waitForTimeout(400);
    expect(await box(page, PANEL)).toEqual(panel0);
  }
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_panel_measures.png` });
  await page.getByTestId('quant-measures-menu').getByRole('button', { name: 'Done' }).click();
  await expect(page.getByTestId('quant-host-card')).toHaveAttribute('data-state', 'ready', { timeout: 90_000 });
  expect(await box(page, PANEL)).toEqual(panel0);

  // 4. The relative axis, from the panel: a band under the plot; the plot keeps its box, the reads move down by it.
  const plot0 = await box(page, PLOT);
  const reads0 = await box(page, READS);
  await page.getByTestId('quant-host-axis-frame-relative').click();
  await page.getByTestId('quant-host-axis-frame-anchor').selectOption('centre');
  const axis = page.getByTestId('quant-track-axis').first();
  await expect(axis).toBeVisible();
  const a = (await axis.boundingBox())!;
  const plot1 = await box(page, PLOT);
  const reads1 = await box(page, READS);
  expect(plot1.y).toBeCloseTo(plot0.y, 0);
  expect(plot1.height).toBeCloseTo(plot0.height, 0);
  expect(a.y).toBeGreaterThanOrEqual(plot1.y + plot1.height - 0.5);         // no intersection with the plot
  expect(a.height).toBeCloseTo(20, 0);
  expect(reads1.y - reads0.y).toBeCloseTo(a.height, 0);                     // the rows below shift by the band
  const ticks = JSON.parse((await axis.getAttribute('data-ticks'))!) as Array<[number, string]>;
  expect(ticks.map(t => t[1])).toContain('0');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_relative_axis.png` });

  // The band's height is a parameter: 30 px moves the reads down by 10 more.
  await page.getByTestId('quant-panel-axis-height').fill('30');
  await expect.poll(async () => (await axis.boundingBox())!.height).toBeCloseTo(30, 0);
  expect((await box(page, READS)).y - reads0.y).toBeCloseTo(30, 0);

  // 5. The switch takes the band off: the layout is as before.
  await page.getByTestId('quant-panel-relative-axis').uncheck();
  await expect(page.getByTestId('quant-track-axis')).toHaveCount(0);
  expect((await box(page, READS)).y).toBeCloseTo(reads0.y, 0);
  await page.getByTestId('quant-panel-relative-axis').check();
  await expect(page.getByTestId('quant-track-axis').first()).toBeVisible();

  // 6. × closes the panel: no armed Select window, no band; the axis stays (a view setting). The tile reopens it with
  //    its last inputs.
  await page.getByTestId('quant-host-select-window').click();
  expect(await getState(page, s => s.quantSelecting)).toBe(true);
  await header.getByRole('button', { name: 'Close panel' }).click();
  await expect(page.getByTestId('quant-host')).toHaveCount(0);
  expect(await getState(page, s => [s.windowQuant.openIn, s.quantSelecting])).toEqual([null, false]);
  await expect(page.getByTestId('quant-track-band-capture')).toHaveCount(0);
  await expect(page.getByTestId('quant-track-axis').first()).toBeVisible();
  await panelButton(page, 'quantify-window').first().click();
  await expect(page.getByTestId('quant-measures-button')).toContainText(`${n} measure`);
  await expect(page.getByTestId('quant-host-axis-frame')).toHaveAttribute('data-mode', 'relative');
  expect(await getState(page, s => s.windowQuant.window)).toMatchObject({ chrom: 'chr19' });

  // 7. Figure export draws the band as the screen does: its label and ticks under the metaprofile, not over it.
  await header.getByRole('button', { name: 'Close panel' }).click();
  await expect(page.getByTestId('quant-host')).toHaveCount(0);
  await page.getByTestId('export-screenshot-button').click();
  await page.getByRole('button', { name: 'SVG', exact: true }).click();
  const pending = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Export SVG', exact: true }).click();
  const file = test.info().outputPath('figure.svg');
  await (await pending).saveAs(file);
  const svg = readFileSync(file, 'utf8');
  expect(svg).toContain('bp from the view centre');
  expect(errors).toEqual([]);
});

/** The metaprofile row of a dataset panel (its canvas). */
const metaOf = (page: Page, panelId: string) =>
  page.locator(`[data-track-panel="${panelId}"][data-track-type="composite-__default_metaprofile__"] ${PLOT}`).first();
/** What the card quantifies: its view and its panels' state keys (useWindowQuant's request key). */
const cardScope = async (page: Page) => {
  const key = JSON.parse((await page.getByTestId('quant-host-card').getAttribute('data-request-key'))!);
  return { view: key.v.slice(1) as [string, number, number], keys: (key.p as string[]).map(x => x.split(':')[0]) };
};
async function quantifyFromRow(page: Page, panelId: string) {
  const c = (await metaOf(page, panelId).boundingBox())!;
  await page.mouse.click(c.x + c.width / 2, c.y + c.height / 2, { button: 'right' });
  await page.getByTestId('track-context-menu').getByRole('menuitem', { name: 'Quantify window…' }).click();
  await expect(page.getByTestId('quant-host-card')).toBeVisible({ timeout: 30_000 });
}

test('linked copy, Per panel and split panels: Quantify opens from the clicked row and quantifies that panel; the axis band in each', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server);
  await clickPanelAction(page, 'panel-add-copy');
  await expect.poll(() => getState(page, s => s.panels.filter((p: any) => p.contentType === 'dataset').length)).toBe(2);
  const [a, b] = await getState(page, s => s.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => p.id)) as string[];
  const keyOf = (id: string) => getState(page, new Function('s', `const p = s.panels.find(q => q.id === ${JSON.stringify(id)}); return p.stateKey ?? p.datasetId;`) as any) as Promise<string>;
  await expect(metaOf(page, b)).toBeVisible({ timeout: 30_000 });

  // Linked view: the second panel's row → the panel opens in the shared panel area, on that panel's reads.
  await quantifyFromRow(page, b);
  expect(await getState(page, s => [...s.selectedDatasets])).toContain(b);
  await expect.poll(async () => (await cardScope(page)).keys).toEqual([await keyOf(b)]);
  // The first panel's row: it now quantifies that one.
  await quantifyFromRow(page, a);
  await expect.poll(async () => (await cardScope(page)).keys).toEqual([await keyOf(a)]);
  expect(await page.locator(PANEL).count()).toBe(1);

  // The relative axis: a band under every panel's metaprofile, never over it.
  await page.getByTestId('quant-host-axis-frame-relative').click();
  await page.getByTestId('quant-host-axis-frame-anchor').selectOption('centre');
  for (const id of [a, b]) {
    const plot = (await metaOf(page, id).boundingBox())!;
    const band = (await page.locator(`[data-track-panel="${id}"] [data-testid="quant-track-axis"]`).first().boundingBox())!;
    expect(band.y).toBeGreaterThanOrEqual(plot.y + plot.height - 0.5);
  }

  // Per panel: the second panel moves; Quantify from its row uses its own view.
  await page.getByTestId('nav-mode-perPanel').click();
  await page.evaluate(id => (window as any).__FIBERBROWSER_STORE__.getState().setPanelViewport(id, 47_515_000, 47_517_000), b);
  const moved = await getState(page, new Function('s', `return s.panels.find(q => q.id === ${JSON.stringify(b)}).viewportOverride ?? null;`) as any) as any;
  expect(moved).toMatchObject({ start: 47_515_000, end: 47_517_000 });
  await quantifyFromRow(page, b);
  await expect.poll(async () => (await cardScope(page)).view).toEqual([moved.chrom, moved.start, moved.end]);
  await expect.poll(async () => (await cardScope(page)).keys).toEqual([await keyOf(b)]);
  await page.getByTestId('nav-mode-linked').click();

  // Split panels (by strand): a split panel's row quantifies that split's reads.
  const split = await page.evaluate(id => (window as any).__FIBERBROWSER_STORE__.getState().splitPanelByStrand(id) as string, a);
  expect(split).toBeTruthy();
  expect(await getState(page, s => s.panels.filter((p: any) => p.strand).map((p: any) => p.strand).sort())).toEqual(['CT', 'GA']);
  await expect(metaOf(page, split)).toBeVisible({ timeout: 30_000 });
  await quantifyFromRow(page, split);
  await expect.poll(async () => (await cardScope(page)).keys).toEqual([await keyOf(split)]);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_split_quantify.png` });
  expect(errors).toEqual([]);
});

test('minimized or behind another drawer tab: no window band; restored: the band is back', async ({ server, page }) => {
  test.setTimeout(150_000);
  await openAt(page, server);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow({ chrom: 'chr19', from: 47_515_800, to: 47_516_500 }));
  await panelButton(page, 'quantify-window').first().click();
  const band = page.getByTestId('quant-track-band-shade');
  await expect(band.first()).toBeVisible({ timeout: 30_000 });

  // Minimized (as a session or a script leaves it): the band goes; the rail tile restores the panel and the band.
  const id = await getState(page, s => s.panels.find((p: any) => p.contentType === 'quantify-window').id) as string;
  await page.evaluate(pid => (window as any).__FIBERBROWSER_STORE__.getState().setPanelCollapsed(pid, true), id);
  await expect(band).toHaveCount(0);
  expect(await getState(page, s => s.windowQuant.openIn)).toBe('track');
  await panelButton(page, 'quantify-window').first().click();
  await expect(page.getByTestId('quant-host')).toBeVisible();
  await expect(band.first()).toBeVisible();

  // Behind another tab of the side-panel drawer: the band goes; its tab brings both back.
  await page.locator('[data-testid="panel-dock-toggle-quantify-window"]:visible').first().click();
  await panelButton(page, 'read-stats').first().click();
  await page.waitForTimeout(500);
  if (await page.locator('[data-testid="analysis-overlay"] [data-panel-content-type="read-stats"]').count() === 0) {
    await page.locator('[data-testid="panel-dock-toggle-read-stats"]:visible').first().click();
  }
  const tabs = page.getByTestId('analysis-overlay-tabs');
  await expect(tabs).toBeVisible({ timeout: 20_000 });
  await tabs.getByTestId('analysis-overlay-tab-read-stats').click();
  await expect(band).toHaveCount(0);
  await tabs.getByTestId('analysis-overlay-tab-quantify-window').click();
  await expect(band.first()).toBeVisible();
});
