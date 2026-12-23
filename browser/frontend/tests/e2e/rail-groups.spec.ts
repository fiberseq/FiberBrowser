/**
 * Rail layout A (3.2): the analysis panel tiles in groups (Find, Reads, Variants, Compare, Data, View, Tools), each
 * under a header that folds it to a colour strip. Folds are this viewer's preference (localStorage
 * `fiberbrowser_rail_folds`), restored after a reload; the defaults follow the window height (Compare, View and
 * Tools folded; Data too under 960 px); the open panel's group never folds (railAutoFold); a tile in a folded group
 * still opens its panel through the strip. The strip launcher and the eye menu use the same groups.
 *
 * FIBERBROWSER_RAIL_GROUP_SHOTS=<dir> also saves the rail at 1440x900 and 1440x1080 (default folds and all open).
 */
import fs from 'node:fs';
import path from 'node:path';
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
import { hubFlagOn, openRailTile, variantsClassicOn } from './fixtures/panelActions';

const SHOTS = process.env.FIBERBROWSER_RAIL_GROUP_SHOTS?.trim();

async function openApp(page: Page, url: string, size = { width: 1440, height: 900 }) {
  await page.setViewportSize(size);
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    // A clean viewer once per test; reloads keep what the test stored.
    if (!sessionStorage.getItem('rail-groups-spec')) {
      localStorage.clear();
      sessionStorage.setItem('rail-groups-spec', '1');
      localStorage.setItem('fiberbrowser_panel_launcher', 'rail');
      localStorage.setItem('fiberbrowser_panel_rail_coach_seen', '1');
    }
  });
  await page.goto(url);
  await page.waitForLoadState('networkidle');
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('panel-rail')).toBeVisible();
}

const folds = (page: Page) => page.evaluate(() => {
  try { return JSON.parse(localStorage.getItem('fiberbrowser_rail_folds') ?? 'null')?.folds ?? null; } catch { return 'unreadable'; }
});
const headers = (page: Page) => page.locator('[data-rail-group-header]').evaluateAll(els =>
  els.map(el => `${el.getAttribute('data-rail-group-header')}:${el.getAttribute('aria-expanded') === 'true' ? 'open' : 'folded'}`));

async function railShot(page: Page, name: string) {
  if (!SHOTS) return;
  fs.mkdirSync(SHOTS, { recursive: true });
  await page.mouse.move(10, 300);
  await page.waitForTimeout(300);
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`) });
  const rail = page.getByTestId('sidebar-rail');
  const box = (await rail.boundingBox())!;
  await page.screenshot({ path: path.join(SHOTS, `${name}_rail.png`), clip: { x: box.x - 4, y: box.y, width: box.width + 4, height: box.height } });
}

test('default folds at 900 px; fold and unfold from the headers, restored after a reload', async ({ server, page }) => {
  test.setTimeout(150_000);
  await openApp(page, server.baseUrl);
  // Find, Reads and Variants open; Data, View and Tools folded to strips (Compare too when it has a panel).
  const h = await headers(page);
  for (const g of ['find:open', 'reads:open', 'variants:open', 'data:folded', 'view:folded', 'tools:folded']) expect(h).toContain(g);
  if (h.some(x => x.startsWith('compare'))) expect(h).toContain('compare:folded');
  expect(h.indexOf('find:open')).toBe(0);
  for (const id of ['feature-hub', 'cluster-detail', 'read-stats', 'variants']) {
    await expect(page.getByTestId(`panel-rail-${id}`)).toBeVisible();
  }
  // 3.2.1: Variants holds the VARS group alone (the Insertion lens is its Inspect › Reads, the graph view opens from
  // ⌘K); the classic layout (?variants_classic=1) keeps 3.2.0's lens and Graph view tiles.
  if (await variantsClassicOn(page)) {
    await expect(page.getByTestId('panel-rail-insertion-lens')).toBeVisible();
  } else {
    await expect(page.getByTestId('panel-rail-insertion-lens')).toHaveCount(0);
    await expect(page.getByTestId('panel-rail-graph-view')).toHaveCount(0);
  }
  if (await hubFlagOn(page)) {
    // 3.2: Footprints, NFRs and Nucleosomes are the hub's Find tabs and the Transcription panel was removed (State
    // rules): no tiles for them.
    for (const id of ['footprint-analysis', 'accessibility', 'nucleosomes', 'transcription-state']) {
      await expect(page.getByTestId(`panel-rail-${id}`)).toHaveCount(0);
    }
  } else {
    // The escape hatch (hub workspace off): the 3.1 panels keep their tiles.
    for (const id of ['footprint-analysis', 'nucleosomes', 'transcription-state']) {
      await expect(page.getByTestId(`panel-rail-${id}`)).toBeVisible();
    }
  }
  for (const id of ['track-browser', 'colormap', 'cluster-features', 'primer-design', 'history']) {
    await expect(page.getByTestId(`panel-rail-${id}`)).toHaveCount(0);
  }
  await expect(page.getByTestId('panel-rail-group-view-strip')).toHaveAttribute('data-rail-group-panels', 'colormap cluster-features');
  await expect(page.getByTestId('panel-rail-group-view-strip').locator('.fb-rail-group-strip-bar > span')).toHaveCount(2);
  // Nothing stored until the viewer folds something.
  expect(await folds(page)).toBeNull();
  await railShot(page, 'rail_1440x900_default');

  // Fold Find from its header; unfold View.
  await page.getByTestId('panel-rail-group-find').click();
  await expect(page.getByTestId('panel-rail-group-find')).toHaveAttribute('aria-expanded', 'false');
  await expect(page.getByTestId('panel-rail-group-find-strip')).toBeVisible();
  await expect(page.getByTestId('panel-rail-cluster-detail')).toHaveCount(0);
  await page.getByTestId('panel-rail-group-view').click();
  await expect(page.getByTestId('panel-rail-colormap')).toBeVisible();
  expect(await folds(page)).toEqual({ find: true, view: false });

  // Restored after a reload (localStorage, not the session).
  await page.reload();
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('panel-rail-group-find-strip')).toBeVisible();
  await expect(page.getByTestId('panel-rail-colormap')).toBeVisible();
  await expect(page.getByTestId('panel-rail-cluster-detail')).toHaveCount(0);
  const session = await page.evaluate(() => JSON.stringify((window as any).__FIBERBROWSER_STORE__.getState().panels ?? []));
  expect(session).not.toContain('rail_folds');

  // A taller window: Data starts open (its default), the viewer's own folds stay.
  await page.setViewportSize({ width: 1440, height: 1080 });
  await expect(page.getByTestId('panel-rail-track-browser')).toBeVisible();
  await expect(page.getByTestId('panel-rail-group-find-strip')).toBeVisible();
});

test('a tile in a folded group opens its panel through the strip; the open panel\'s group never folds', async ({ server, page }) => {
  test.setTimeout(150_000);
  await openApp(page, server.baseUrl);
  // Tools is folded: its strip unfolds it and focuses the first tile; Find sequence opens.
  const strip = page.getByTestId('panel-rail-group-tools-strip');
  // (At 900 px the launchers may scroll: bring the end of the list into view, past the bottom fade.)
  await page.getByTestId('panel-rail-launchers').evaluate(el => { el.scrollTop = el.scrollHeight; });
  await page.waitForTimeout(400);
  await strip.hover();
  await expect(page.getByTestId('panel-rail-tooltip')).toContainText('Tools panels');
  await strip.click();
  await expect(page.getByTestId('panel-rail-group-tools')).toHaveAttribute('aria-expanded', 'true');
  await expect(page.getByTestId('panel-rail-primer-design')).toBeFocused();
  await page.getByTestId('panel-rail-sequence-search').click();
  await expect(page.locator('[data-panel-content-type="sequence-search"]').first()).toBeVisible();
  await expect(page.getByTestId('panel-rail-sequence-search')).toHaveAttribute('aria-pressed', 'true');

  // Folding Tools while Find sequence is open: it stays unfolded (railAutoFold) and says so; it folds once closed.
  await page.getByTestId('panel-rail-group-tools').click();
  await expect(page.getByTestId('panel-rail-sequence-search')).toBeVisible();
  await expect(page.getByTestId('panel-rail-group-tools')).toHaveAttribute('title', /stays unfolded/);
  await page.getByTestId('panel-rail-sequence-search').click();
  await expect(page.locator('[data-panel-content-type="sequence-search"]')).toHaveCount(0);
  await expect(page.getByTestId('panel-rail-group-tools-strip')).toBeVisible();

  // Labeling opened elsewhere (⌘K): View, folded by default, unfolds while it is open.
  await page.getByTestId('command-palette-button').click();
  await page.getByTestId('command-palette-input').fill('Labeling panel');
  await page.getByTestId('command-palette').locator('[data-palette-item="panel:colormap"]').click();
  await expect(page.locator('[data-panel-content-type="colormap"]').first()).toBeVisible();
  await expect(page.getByTestId('panel-rail-colormap')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByTestId('panel-rail-group-view')).toHaveAttribute('aria-expanded', 'true');
  // Panel headers follow the tile colours (3.2: Labeling #9f1239).
  const header = await page.locator('[data-panel-content-type="colormap"]').first().evaluate(el => {
    const panel = el.closest('[data-panel-id]') ?? el;
    const bar = Array.from(panel.querySelectorAll<HTMLElement>('*')).find(x => getComputedStyle(x).backgroundColor === 'rgb(159, 18, 57)');
    return Boolean(bar);
  });
  expect(header).toBe(true);
  await page.getByTestId('panel-rail-colormap').click();
  await expect(page.getByTestId('panel-rail-group-view-strip')).toBeVisible();

  // The e2e helper does the same for any folded tile.
  await openRailTile(page, 'cluster-features');
  await expect(page.locator('[data-panel-content-type="cluster-features"]').first()).toBeVisible();
});

test('Tutorial has no tile: the ⋮ menu and ⌘K open it; strip mode and the eye menu use the same groups', async ({ server, page }) => {
  test.setTimeout(150_000);
  await openApp(page, server.baseUrl);
  await expect(page.getByTestId('panel-rail-history')).toHaveCount(0);
  await expect(page.locator('[data-rail-group-panels~="history"]')).toHaveCount(0);
  await page.getByTestId('toolbar-more-button').click();
  await page.getByTestId('tutorial-menu-button').click();
  await expect(page.locator('[data-panel-content-type="history"]').first()).toBeVisible();
  await page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const p of s.panels.filter((x: { contentType: string }) => x.contentType === 'history')) s.closeAnalysisPanel(p.id);
  });
  await page.getByTestId('command-palette-button').click();
  await page.getByTestId('command-palette-input').fill('Tutorial');
  await expect(page.getByTestId('command-palette').locator('[data-palette-item="panel:history"]')).toBeVisible();
  await page.keyboard.press('Escape');

  // The eye menu lists the rail's groups.
  await page.getByTestId('panel-rail-configure').click();
  const menu = page.getByTestId('panel-rail-menu');
  for (const label of ['Find', 'Reads', 'Variants', 'Data', 'View', 'Tools']) await expect(menu).toContainText(label);
  await expect(menu).not.toContainText('Tutorial');
  await page.keyboard.press('Escape');

  // The classic strip: the same order, a divider between groups, no Tutorial chip.
  await page.evaluate(() => localStorage.setItem('fiberbrowser_panel_launcher', 'strip'));
  await page.reload();
  await expect(page.getByTestId('analysis-strip')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('analysis-strip-button-history')).toHaveCount(0);
  await expect(page.locator('[data-rail-group-header]')).toHaveCount(0);
});

test('screenshots: the rail at 1440x900 and 1440x1080, default folds and all open (FIBERBROWSER_RAIL_GROUP_SHOTS)', async ({ server, page }) => {
  test.skip(!SHOTS, 'set FIBERBROWSER_RAIL_GROUP_SHOTS=<dir>');
  test.setTimeout(150_000);
  await openApp(page, server.baseUrl);
  await railShot(page, 'rail_1440x900_default');
  // The end of the launchers (the folded groups' strips) when they scroll.
  await page.getByTestId('panel-rail-launchers').evaluate(el => { el.scrollTop = el.scrollHeight; });
  await railShot(page, 'rail_1440x900_default_scrolled');
  await page.getByTestId('panel-rail-launchers').evaluate(el => { el.scrollTop = 0; });
  await openRailTile(page, 'feature-hub');
  await expect(page.locator('[data-panel-content-type="feature-hub"]').first()).toBeVisible();
  await railShot(page, 'rail_1440x900_hub_open');
  await openRailTile(page, 'feature-hub');
  await page.evaluate(() => localStorage.setItem('fiberbrowser_rail_folds', JSON.stringify({ v: 1, folds: { find: false, reads: false, variants: false, compare: false, data: false, view: false, tools: false }, autoFold: true })));
  await page.setViewportSize({ width: 1440, height: 1080 });
  await page.reload();
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await railShot(page, 'rail_1440x1080_all_open');
  // The end of the list, all open: the 3.2 colours of Labeling, Rules and Find sequence.
  await page.getByTestId('panel-rail-launchers').evaluate(el => { el.scrollTop = el.scrollHeight; });
  await railShot(page, 'rail_1440x1080_all_open_scrolled');
  await page.evaluate(() => localStorage.setItem('fiberhmm_darkmode', 'true'));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.evaluate(() => localStorage.removeItem('fiberbrowser_rail_folds'));
  await page.reload();
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await railShot(page, 'rail_1440x900_default_dark');
});
