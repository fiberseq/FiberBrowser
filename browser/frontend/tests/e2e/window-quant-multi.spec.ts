/**
 * Several windows on the main metaprofile (feat/window-quant-multi), on the tracked NAPA demo BAM with two genes in view
 * (answered here: the demo reference has no annotation):
 *
 *   two windows → two coloured, labelled boxes → Quantify → bar groups in the boxes' colours, the card's numbers equal
 *   the curve inside each box (the panel's own reads and bins) → a window's statistic set to max → relative axis from a
 *   gene's TSS → a third window typed −100..200 → three boxes and three colours of bars.
 * The windows are set in the Quantify window panel (3.1.2 port: the metaprofile row has no controls; the panel's rail
 * tile opens it, "+ Window" sits beside the window's bounds). A second test: the hub's Compare › Quantify on the same
 * windows draws a bar group per window, and its link opens the panel.
 */
import { test, expect, panelButton } from './fixtures/server';
import { pinHubFlag } from './fixtures/panelActions';
import type { Page } from '@playwright/test';
import type { ServerFixture } from './fixtures/server';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const GENES = [
  { id: 'GPLUS', name: 'GPLUS', chrom: 'chr19', start: 47_515_400, end: 47_530_000, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GMINUS', name: 'GMINUS', chrom: 'chr19', start: 47_500_000, end: 47_516_500, strand: '-', biotype: 'protein_coding', exons: [] },
];

const getState = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function openAt(page: Page, server: ServerFixture, hub?: boolean) {
  await page.route('**/api/genes**', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({ genes: GENES }) }));
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
  });
  if (hub !== undefined) await pinHubFlag(page, hub);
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

async function dragOn(page: Page, f0: number, f1: number) {
  const cap = page.getByTestId('quant-track-band-capture').first();
  await expect(cap).toBeVisible();
  const b = (await cap.boundingBox())!;
  await page.mouse.move(b.x + b.width * f0, b.y + b.height / 2);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width * f1, b.y + b.height / 2, { steps: 8 });
  await page.mouse.up();
}

const chart = (page: Page) => page.getByTestId('quant-host-card').getByTestId('quant-chart');

test('two windows on the main metaprofile: coloured boxes, matching bar groups, card = curve in each box, max, relative third window', async ({ server, page }) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server);
  const view0 = await getState(page, s => [s.start, s.end] as [number, number]);
  // The Quantify window panel: its rail tile (the row carries no controls).
  await panelButton(page, 'quantify-window').first().click();
  const host = page.getByTestId('quant-host-card');
  await expect(host).toBeVisible();

  // Window 1 by Select window and a drag; window 2 by "+ Window" and a drag.
  await page.getByTestId('quant-host-select-window').click();
  await dragOn(page, 0.25, 0.35);
  await page.getByTestId('quant-host-window-bar-add-window').click();
  await dragOn(page, 0.55, 0.7);
  const wins = await getState(page, s => s.windowQuant.windows.map((w: any) => ({ id: w.id, from: w.from, to: w.to, color: w.color, name: w.name })));
  expect(wins).toHaveLength(2);
  expect(wins[0].color).not.toBe(wins[1].color);
  expect(await getState(page, s => [s.start, s.end])).toEqual(view0);
  // Two boxes: the active one (editable) and the other, each in its window's colour, each labelled.
  // The store has both windows; the boxes follow on the next render (a loaded machine can be a frame behind).
  const boxColors = async () => [
    ...(await page.getByTestId('quant-track-band-box').evaluateAll(els => els.map(e => e.getAttribute('data-color')))),
    ...(await page.getByTestId('quant-track-band-shade').evaluateAll(els => els.map(e => e.getAttribute('data-color')))),
  ].filter(Boolean).sort();
  await expect.poll(async () => [...new Set(await boxColors())], { timeout: 10_000 }).toEqual([...new Set(wins.map(w => w.color))].sort());
  await expect(page.getByTestId('quant-track-band-label').first()).toContainText(wins[1].name);
  if (SHOTS) { const c = (await page.locator('[data-testid^="composite-track-canvas-__default_metaprofile__"]').first().boundingBox())!; await page.screenshot({ path: `${SHOTS}/multi_two_boxes.png`, clip: { x: 0, y: Math.max(0, c.y - 110), width: 1600, height: c.height + 160 } }); }

  // Quantify: one bar group per window, in its colour; the panel's own reads (the curve is computed here while a
  // window is quantified).
  await expect(host).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  expect(new Set(JSON.parse((await chart(page).getAttribute('data-window-colors'))!))).toEqual(new Set(wins.map(w => w.color)));
  const cellWins = JSON.parse((await chart(page).getAttribute('data-windows'))!) as string[];
  expect(new Set(cellWins)).toEqual(new Set(wins.map(w => w.id)));
  await expect(host.getByTestId('quant-measures')).toContainText('2 windows');
  await expect(host.getByTestId('quant-measures')).toContainText("reads: the panel's curve reads");

  // The card equals the curve inside each box (the drawn dataset metaprofile's mean over the box's bins).
  const agree = await page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const el = document.querySelector('[data-testid="quant-host-card"] [data-testid="quant-chart"]')!;
    const vals = JSON.parse(el.getAttribute('data-values')!) as Array<number | null>;
    const cells = JSON.parse(el.getAttribute('data-cells')!) as string[];
    const out: Array<[string, number | null, number | null]> = [];
    cells.forEach((cell, i) => {
      const [wid, rest] = cell.split('::');
      const key = rest.split('|')[0].replace(/^layer:/, '');
      const w = s.windowQuant.windows.find((x: any) => x.id === wid);
      const dp = Object.values(s.datasetProfiles as Record<string, any>)[0];
      const arr = dp?.layers?.[key] as number[] | undefined;
      if (!w || !arr) return;
      const n = arr.length, bin = (s.end - s.start) / n;
      let sum = 0, ws = 0;
      for (let j = 0; j < n; j++) { const a = s.start + j * bin; const f = Math.max(0, Math.min(a + bin, w.to) - Math.max(a, w.from)) / bin; if (f > 0 && Number.isFinite(arr[j])) { sum += f * arr[j]; ws += f; } }
      out.push([cell, vals[i], ws ? sum / ws : null]);
    });
    return out;
  });
  console.log('[multi] card vs curve per box:\n' + agree.map(a => a.join('\t')).join('\n'));
  expect(agree.length).toBeGreaterThanOrEqual(2);
  for (const [, card, curve] of agree) if (card != null && curve != null) expect(Math.abs(card - curve)).toBeLessThan(1e-6);
  if (SHOTS) { await page.waitForTimeout(300); await page.screenshot({ path: `${SHOTS}/multi_card_two_windows.png` }); }

  // Window 2's statistic: max (the peak of the curve in its box); the card says so.
  const list = page.getByTestId('quant-host-window-list');
  await expect(list.getByTestId('quant-window-chip')).toHaveCount(2);
  await list.locator(`[data-testid="quant-window-chip"][data-window-id="${wins[1].id}"]`).getByTestId('quant-window-stat').selectOption('max');
  await expect(host.getByTestId('quant-measures')).toContainText('· max', { timeout: 30_000 });
  await expect(host).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  await expect(host.getByTestId('quant-axis')).toContainText('peak fraction of covered bp');

  // Relative axis from GMINUS's TSS; a third window typed −100..200 (stored relative): three boxes, three colours.
  await page.getByTestId('quant-host').getByTestId('quant-host-axis-frame-relative').click();
  await page.getByTestId('quant-host').getByTestId('quant-host-axis-frame-gene').selectOption('GMINUS');
  await page.getByTestId('quant-host-window-bar-add-window').click();
  await page.keyboard.press('Escape');
  const fields = page.getByTestId('quant-host-window-bar');
  await fields.getByTestId('quant-window-from').fill('-100');
  await fields.getByTestId('quant-window-to').fill('200');
  await fields.getByTestId('quant-window-to').press('Enter');
  await expect.poll(() => getState(page, s => s.windowQuant.windows.length)).toBe(3);
  const w3 = await getState(page, s => s.windowQuant.windows[2]);
  expect([w3.from, w3.to, w3.relative]).toEqual([-100, 200, true]);
  await expect(host).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  await expect.poll(async () => JSON.parse((await chart(page).getAttribute('data-window-colors'))!).length, { timeout: 30_000 }).toBe(3);
  await expect(host.getByTestId('quant-measures')).toContainText('−100 to +200 bp');
  await expect.poll(async () => (await page.getByTestId('quant-track-band-box').count()) + (await page.getByTestId('quant-track-band-shade').count())).toBe(3);
  if (SHOTS) { await page.waitForTimeout(300); await page.screenshot({ path: `${SHOTS}/multi_three_windows_relative.png` }); }
  expect(errors).toEqual([]);
});

test('the hub\'s Compare › Quantify on the panel\'s windows: a bar group per window; its link opens the panel', async ({ server, page }) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server, true);
  await panelButton(page, 'quantify-window').first().click();
  await page.getByTestId('quant-host-select-window').click();
  await dragOn(page, 0.25, 0.35);
  await page.getByTestId('quant-host-window-bar-add-window').click();
  await dragOn(page, 0.55, 0.7);
  const wins = await getState(page, s => s.windowQuant.windows.map((w: any) => w.color as string));
  expect(wins).toHaveLength(2);
  await page.keyboard.press('Escape');

  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible({ timeout: 30_000 });
  await hub.getByTestId('hub-nav-quantify').click();
  await expect(hub.getByTestId('hub-quant-windows')).toHaveAttribute('data-count', '2');
  // The panel's Metaprofile section, here too.
  await expect(hub.getByTestId('hub-quant-metaprofile')).toBeVisible();
  await hub.getByTestId('hub-quant-compare-datasets').click();
  await hub.getByTestId('hub-quant-bounds-window').click();
  const card = hub.getByTestId('hub-quant-card');
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 90_000 });
  await expect.poll(async () => new Set(JSON.parse((await card.getByTestId('quant-chart').getAttribute('data-window-colors')) ?? '[]')), { timeout: 30_000 })
    .toEqual(new Set(wins));
  await expect(card.getByTestId('quant-measures')).toContainText('2 windows');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/multi_hub_two_windows.png` });

  await hub.getByTestId('hub-quant-open-panel').click();
  await expect(hub).toHaveCount(0);
  await expect(page.getByTestId('analysis-panel-header-quantify-window')).toBeVisible();
  await expect(page.getByTestId('quant-host-window-list').getByTestId('quant-window-chip')).toHaveCount(2);
  expect(errors).toEqual([]);
});
