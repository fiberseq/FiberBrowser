/**
 * Quantify a window, the owner's steps (fix/window-quant-ux), on the tracked NAPA demo BAM with two genes in view
 * (answered here: the demo reference has no annotation):
 *
 *   click the metaprofile row → nothing moves or reloads → the row has no controls → Quantify window panel → Select
 *   window → drag → the band → x-axis: relative, from the TSS of a chosen gene (the picker lists the genes in view; the
 *   relative axis band under the plot) → type −100..200 → bars → the same window typed in genome bp gives the same
 *   numbers.
 */
import { test, expect, panelButton } from './fixtures/server';
import type { Page } from '@playwright/test';
import type { ServerFixture } from './fixtures/server';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
// GMINUS's TSS is its last base (end − 1 = 47,516,499); GPLUS's its first (47,515,400). GMINUS is nearer the centre.
const GENES = [
  { id: 'GPLUS', name: 'GPLUS', chrom: 'chr19', start: 47_515_400, end: 47_530_000, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GMINUS', name: 'GMINUS', chrom: 'chr19', start: 47_500_000, end: 47_516_500, strand: '-', biotype: 'protein_coding', exons: [] },
];

const getState = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function openAt(page: Page, server: ServerFixture) {
  await page.route('**/api/genes**', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({ genes: GENES }) }));
  await page.setViewportSize({ width: 1600, height: 1000 });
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
  await expect.poll(() => getState(page, s => s.genes.length), { timeout: 20_000 }).toBe(2);
  await page.waitForTimeout(1500);
}

const shown = async (page: Page) => JSON.parse((await page.getByTestId('quant-host-card').getByTestId('quant-chart').getAttribute('data-values'))!) as Array<number | null>;

test('the owner\'s steps: click (no reload), Select window, drag, gene anchor, −100..200, Quantify = the genome-bp window', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server);
  const view0 = await getState(page, s => [s.start, s.end] as [number, number]);
  const canvas = page.locator('[data-testid^="composite-track-canvas-__default_metaprofile__"]').first();
  await expect(canvas).toBeVisible({ timeout: 30_000 });
  const box = (await canvas.boundingBox())!;

  // 1. A click on the metaprofile (and a 1 px wobble) moves nothing and asks for no new view.
  const viewRequests: string[] = [];
  page.on('request', q => { const u = q.url(); if (u.includes('/api/reads/compact') && !u.includes('prefetch=true')) viewRequests.push(u); });
  await page.mouse.click(box.x + box.width * 0.5, box.y + box.height * 0.6);
  await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.6);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.3 + 1, box.y + box.height * 0.6);
  await page.mouse.up();
  await page.waitForTimeout(1500);
  expect(await getState(page, s => [s.start, s.end])).toEqual(view0);
  expect(viewRequests).toEqual([]);

  // 2. The row carries no controls (3.1.2); they are in the Quantify window panel. Select window: the hint shows on the
  //    row; a drag sets the window and never zooms; the mode ends with the drag.
  await expect(page.locator('[data-testid="quant-track-tools"], [data-testid="quant-track-window-bar"]')).toHaveCount(0);
  await panelButton(page, 'quantify-window').first().click();
  const host = page.getByTestId('quant-host');
  const select = host.getByTestId('quant-host-select-window');
  await expect(select).toHaveText('▭ Select window');
  await select.click();
  await expect(page.getByTestId('quant-track-select-hint').first()).toHaveText('Drag across the profile to set a window · Esc to stop');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_selecting_hint.png` });
  // Esc leaves the mode; the toggle enters it again.
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('quant-track-select-hint')).toHaveCount(0);
  await select.click();
  const cap = page.getByTestId('quant-track-band-capture').first();
  const cb = (await cap.boundingBox())!;
  await page.mouse.move(cb.x + cb.width * 0.35, cb.y + cb.height / 2);
  await page.mouse.down();
  await page.mouse.move(cb.x + cb.width * 0.55, cb.y + cb.height / 2, { steps: 8 });
  await page.mouse.up();
  const dragged = await getState(page, s => s.windowQuant.window);
  expect(dragged.relative).toBeFalsy();
  expect(dragged.to - dragged.from).toBeGreaterThan(100);
  expect(await getState(page, s => [s.start, s.end])).toEqual(view0);
  expect(await getState(page, s => s.quantSelecting)).toBe(false);
  await expect(page.getByTestId('quant-track-band-shade').first()).toBeVisible();

  // 3. The x-axis: relative, from the TSS; the picker lists the genes in view (nearest first); choose GMINUS.
  await host.getByTestId('quant-host-axis-frame-relative').click();
  const genePick = host.getByTestId('quant-host-axis-frame-gene');
  await expect(genePick).toBeVisible();
  const options = await genePick.locator('option').allTextContents();
  expect(options[0]).toBe('nearest gene: GMINUS');
  expect(options).toContain('GMINUS (−) · TSS 47,516,499');
  expect(options).toContain('GPLUS (+) · TSS 47,515,400');
  await genePick.selectOption('GMINUS');
  await expect(host.getByTestId('quant-host-axis-frame-label')).toHaveText('Distance from the TSS of GMINUS (bp, gene on − strand)');
  await expect(host.getByTestId('quant-host-axis-frame-flip')).toBeVisible();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after_gene_picker.png` });
  // The relative axis: its own band under the plot, 0 at the TSS.
  const ticks = JSON.parse((await page.getByTestId('quant-track-axis').first().getAttribute('data-ticks'))!) as Array<[number, string]>;
  expect(ticks.map(t => t[1])).toContain('0');

  // 4. Type −100..200 (bp from the TSS) in the panel's window fields: stored relative.
  const bar = page.getByTestId('quant-host-window-bar');
  await bar.getByTestId('quant-window-from').fill('-100');
  await bar.getByTestId('quant-window-to').fill('200');
  await bar.getByTestId('quant-window-to').press('Enter');
  await expect.poll(() => getState(page, s => s.windowQuant.window)).toEqual({ chrom: 'chr19', from: -100, to: 200, relative: true });
  await expect(bar.getByTestId('quant-window-text')).toHaveText('300 bp · −100 to +200 bp from the TSS of GMINUS');

  // 5. Quantify (the card is in the panel): non-empty bars.
  const card = page.getByTestId('quant-host-card');
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  // −100..+200 from a minus-strand TSS at 47,516,499 is genome 47,516,299–47,516,599.
  await expect(card.getByTestId('quant-measures')).toContainText('chr19:47,516,299–47,516,599 (300 bp), −100 to +200 bp from the TSS of GMINUS');
  const rel = await shown(page);
  expect(rel.length).toBeGreaterThan(0);
  expect(rel.some(v => v != null && v > 0)).toBe(true);
  if (SHOTS) { await page.waitForTimeout(300); await page.screenshot({ path: `${SHOTS}/after_quantify_relative.png` }); }

  // 6. The same window in genome bp gives the same numbers.
  await host.getByTestId('quant-host-axis-frame-genome').click();
  const fields = page.getByTestId('quant-host-window-bar');
  await fields.getByTestId('quant-window-from').fill('47516299');
  await fields.getByTestId('quant-window-to').fill('47516599');
  await fields.getByTestId('quant-window-to').press('Enter');
  await expect.poll(() => getState(page, s => s.windowQuant.window)).toEqual({ chrom: 'chr19', from: 47_516_299, to: 47_516_599 });
  await expect(card.getByTestId('quant-measures')).not.toContainText('from the TSS', { timeout: 30_000 });
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  expect(await shown(page)).toEqual(rel);
  expect(errors).toEqual([]);
});
