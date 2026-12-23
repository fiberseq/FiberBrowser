/**
 * The classic Variants layout (3.2.1's escape hatch, `?variants_classic=1`, kept for 3.2.x): the 3.2.0 layout exactly
 * (the Variants panel with SNPs / Combinations / SVs, the Insertion lens panel and its tile, the Graph view tile),
 * remembered on this origin, turned off again by `?variants_classic=0`, and independent of the hub workspace flag
 * (the gate runs this spec with the hub on and with FIBERBROWSER_E2E_HUB_FLAG=0). On the synthetic SV BAM
 * (tests/make_sv_demo_bam.py: a 1.5 kb deletion and a 400 bp insertion on chrSV).
 *
 * With FIBERBROWSER_E2E_SHOTS set (a folder), it also saves the V1 screenshots at 1440×900: the rail (default and all
 * groups open), each of the four tabs, Inspect › Reads on the insertion, and the classic layout.
 */
import { test, expect, panelButton } from './fixtures/server';
import type { Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { hubFlagOn, openRailTile, openVariantsAt, showRailTile, variantsClassicOn } from './fixtures/panelActions';

const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const VIEW = { chrom: 'chrSV', start: 8_000, end: 16_000 };
const INS_POS = 14_000;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS?.trim();

test.use({
  fixtureBam: async ({}, use) => {
    const bam = path.join(mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v321-')), 'sv_demo.bam');
    execFileSync(process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python', [path.join(REPO_ROOT, 'tests', 'make_sv_demo_bam.py'), bam], { stdio: 'inherit' });
    await use(bam);
  },
});

async function open(page: Page, baseUrl: string, query = '') {
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    // Once per test (a reload keeps what the page stored: the classic choice is remembered).
    if (!sessionStorage.getItem('v321-cleared')) { localStorage.clear(); sessionStorage.setItem('v321-cleared', '1'); }
  });
  await page.goto(`${baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}${query}`);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
}

const tabs = (page: Page) => page.locator('[data-panel-content-type="variants"] [data-analysis-tab]').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.analysisTab));
/** The analysis panels open (their content types). */
const analysisPanels = (page: Page) => page.evaluate(() => ((window as any).__FIBERBROWSER_STORE__.getState().panels as any[])
  .filter(p => p.contentType !== 'dataset').map(p => p.contentType as string));

async function svMenu(page: Page) {
  const svTrack = page.locator('canvas[data-testid^="sv-track-canvas-"]').first();
  const box = (await svTrack.boundingBox())!;
  const sidebar = Number(await page.locator('canvas[data-copilot-track="reads"]').first().getAttribute('data-track-sidebar')) || 0;
  const x = box.x + sidebar + ((INS_POS - VIEW.start) / (VIEW.end - VIEW.start)) * (box.width - sidebar);
  await page.mouse.click(x, box.y + box.height / 2, { button: 'right' });
  const menu = page.getByTestId('track-context-menu');
  await expect(menu).toBeVisible();
  return menu;
}

test('?variants_classic=1: the 3.2.0 layout (three tabs, the lens panel and tile), remembered; =0 brings 3.2.1 back; the hub flag is its own', async ({ page, server }) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page, server.baseUrl, '&variants_classic=1');
  const hub = await hubFlagOn(page);
  expect(await variantsClassicOn(page)).toBe(true);

  // The rail: Variants and the Insertion lens tile (3.2.0's VARS group, folded by default on the 3.2 rail).
  await showRailTile(page, 'variants');
  await expect(panelButton(page, 'variants')).toBeVisible();
  await expect(panelButton(page, 'insertion-lens')).toBeVisible();

  // The Variants panel: SNPs / Combinations / SVs; the SVs tab has the evidence boxes and the combined split's bar.
  await openRailTile(page, 'variants');
  await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-layout', 'classic');
  expect(await tabs(page)).toEqual(['snps', 'combos', 'svs']);
  await page.locator('[data-panel-content-type="variants"] [data-analysis-tab="svs"]').click();
  await expect(page.getByRole('checkbox', { name: /^Include putative carriers/ })).toBeVisible();
  await expect(page.getByTestId('variants-sv-combo')).toBeVisible();
  const insertion = page.locator('[data-testid="variants-sv"][data-sv^="I:"]').first();
  await expect(insertion).toBeVisible({ timeout: 30_000 });
  await expect(insertion.getByTestId('variants-sv-lens')).toHaveText('Open in lens');

  // Its lens button opens the Insertion lens panel (not Variants › Inspect).
  const lens = page.waitForResponse(r => r.url().includes('/api/insertions/lens') && r.ok());
  await insertion.getByTestId('variants-sv-lens').click();
  await lens;
  await expect(page.locator('[data-panel-content-type="insertion-lens"]')).toHaveCount(1);
  await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'svs');
  // Inspect difference: 3.2.0's floating Difference inspector (a dialog over the reads), not Variants › Inspect.
  await page.locator('[data-testid="variants-sv"][data-sv^="D:"]').first().getByTestId('variants-sv-inspect-difference').click();
  const floating = page.getByTestId('difference-inspector');
  await expect(floating).toBeVisible();
  await expect(floating).toHaveAttribute('role', 'dialog');
  await expect(floating).not.toHaveAttribute('data-docked', 'true');
  await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'svs');
  await floating.getByRole('button', { name: 'Close difference inspection' }).click();
  await expect(floating).toHaveCount(0);
  // The SV row's menu: 3.2.0's two items.
  const menu = await svMenu(page);
  await expect(menu.getByRole('menuitem', { name: 'Insertion lens panel' })).toBeVisible();
  await expect(menu.getByRole('menuitem', { name: 'Variants (SNPs, SVs)' })).toBeVisible();
  await page.keyboard.press('Escape');
  if (SHOTS) {
    mkdirSync(SHOTS, { recursive: true });
    await page.mouse.move(5, 300);
    await page.screenshot({ path: path.join(SHOTS, 'v1_07_classic_layout.png') });
  }

  // Remembered: a reload without the parameter keeps the classic layout.
  await page.reload();
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  expect(await variantsClassicOn(page)).toBe(true);
  await showRailTile(page, 'variants');
  await expect(panelButton(page, 'insertion-lens')).toBeVisible();

  // ?variants_classic=0: 3.2.1 again (Find · Inspect · Genotype · Compare; no lens tile), and the hub flag unchanged.
  await page.goto(`${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}&variants_classic=0`);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  expect(await variantsClassicOn(page)).toBe(false);
  await expect(panelButton(page, 'insertion-lens')).toHaveCount(0);
  await expect(panelButton(page, 'graph-view')).toHaveCount(0);
  await openVariantsAt(page, { tab: 'find', kind: 'svs' });
  expect(await tabs(page)).toEqual(['find', 'inspect', 'genotype', 'compare']);
  expect(await hubFlagOn(page)).toBe(hub);
  expect(await analysisPanels(page)).toContain('variants');
  expect(errors).toEqual([]);
});

test('3.2.1 layout: one Variants panel; the lens opens at Inspect › Reads from every entry; screenshots', async ({ page, server }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page, server.baseUrl);
  expect(await variantsClassicOn(page)).toBe(false);
  const shot = async (name: string) => {
    if (!SHOTS) return;
    mkdirSync(SHOTS, { recursive: true });
    await page.mouse.move(5, 300);
    await page.waitForTimeout(300);
    await page.screenshot({ path: path.join(SHOTS, `${name}.png`) });
  };
  // The rail: VARS holds Variants only (unfold the folded Vars group first).
  await showRailTile(page, 'variants');
  await expect(panelButton(page, 'variants')).toBeVisible();
  await expect(panelButton(page, 'insertion-lens')).toHaveCount(0);
  await shot('v1_01_rail_default');

  // The SV row's menu: one "Variants panel" item; "Open this insertion in the lens" opens Variants › Inspect › Reads.
  let menu = await svMenu(page);
  await expect(menu.getByRole('menuitem', { name: 'Variants panel' })).toBeVisible();
  await expect(menu.getByRole('menuitem', { name: 'Insertion lens panel' })).toHaveCount(0);
  const lens = page.waitForResponse(r => r.url().includes('/api/insertions/lens') && r.ok());
  await menu.getByRole('menuitem', { name: 'Open this insertion in the lens' }).click();
  await lens;
  const panel = page.getByTestId('variants-panel');
  await expect(panel).toHaveAttribute('data-tab', 'inspect');
  await expect(panel).toHaveAttribute('data-inspect-view', 'reads');
  await expect(page.locator('[data-panel-content-type="insertion-lens"]')).toHaveCount(0);
  await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('variants-focus')).toContainText('INS');
  await shot('v1_05_inspect_reads_insertion');

  // Sequence (Identify), Graph and Evidence views.
  await openVariantsAt(page, { tab: 'inspect', view: 'sequence' });
  await expect(panel).toHaveAttribute('data-inspect-view', 'sequence');
  await expect(page.getByTestId('insertion-identify').or(page.getByTestId('identify-no-consensus')).first()).toBeVisible();
  await openVariantsAt(page, { tab: 'inspect', view: 'graph' });
  await expect(page.getByTestId('variants-inspect-graph')).toBeVisible();
  await openVariantsAt(page, { tab: 'inspect', view: 'reads' });
  await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible();
  await shot('v1_03_inspect');

  // Find: SVs (rows, Evidence ▸), the insertions list; the row's lens and Inspect difference go to Inspect.
  await openVariantsAt(page, { tab: 'find', kind: 'svs' });
  const rows = page.getByTestId('variants-sv');
  await expect.poll(() => rows.count(), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
  await page.getByTestId('variants-evidence-toggle').click();
  await expect(page.getByRole('checkbox', { name: /^Include putative carriers/ })).toBeChecked();
  // (3.2.1 V3: tick = select, the row menu holds Inspect difference.)
  await rows.nth(0).getByTestId('variants-sv-select').check();
  await rows.nth(1).getByTestId('variants-sv-select').check();
  await shot('v1_02_find_svs');
  const del = page.locator('[data-testid="variants-sv"][data-sv^="D:"]').first();
  await del.getByTestId('variants-find-row-menu').click();
  await page.getByTestId('variants-sv-inspect-difference').click();
  await expect(panel).toHaveAttribute('data-inspect-view', 'evidence');
  // V4: the Difference inspector docked in Inspect › Evidence (nothing floats over the reads).
  await expect(page.getByTestId('variants-inspect-evidence').getByTestId('difference-inspector')).toHaveAttribute('data-docked', 'true', { timeout: 30_000 });
  await expect(page.getByRole('dialog', { name: 'Inspect difference' })).toHaveCount(0);
  await openVariantsAt(page, { tab: 'find', kind: 'insertions' });
  await expect(page.getByTestId('insertion-lens-list')).toBeVisible();

  // Genotype (V5): the two ticked SVs are its input chips; their genotype groups in one table; Group / Split carry the
  // SV combo bar's test ids for SVs.
  await openVariantsAt(page, { tab: 'genotype' });
  await expect(page.locator('[data-testid="variants-genotype-chips"][data-svs="2"]')).toBeVisible();
  await expect(page.getByTestId('variants-sv-combo-split')).toBeVisible();
  await expect(page.getByTestId('variants-sv-combo-group')).toBeVisible();
  await expect(page.getByTestId('variants-genotype-table')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('variants-combos')).toContainText('Group reads by');
  await shot('v1_04_genotype');

  // Compare (V6): the focused insertion's carriers vs non-carriers, docked (variants-compare.spec.ts covers it in full).
  await openVariantsAt(page, { tab: 'compare' });
  await expect(page.getByTestId('variants-compare')).toHaveAttribute('data-subject', 'variant');
  await expect(page.getByTestId('variant-quant-card')).toBeVisible();
  await shot('v1_06_compare');

  // ⌘K keeps "Insertion lens": Variants › Inspect › Reads on the same insertion.
  await page.keyboard.press('ControlOrMeta+k');
  await page.getByTestId('command-palette-input').fill('insertion lens');
  await page.getByTestId('command-palette').locator('[role="option"][data-palette-item="panel:insertion-lens"]').click();
  await expect(panel).toHaveAttribute('data-tab', 'inspect');
  await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible();
  expect(await analysisPanels(page)).toEqual(['variants']);

  // All rail groups open (mock 01's middle column).
  if (SHOTS) {
    await page.evaluate(() => localStorage.setItem('fiberbrowser_rail_folds', JSON.stringify({ v: 1, folds: { find: false, reads: false, variants: false, compare: false, data: false, view: false, tools: false }, autoFold: false })));
    await page.reload();
    await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
    await shot('v1_01b_rail_all_open');
  }
  expect(errors).toEqual([]);
});
