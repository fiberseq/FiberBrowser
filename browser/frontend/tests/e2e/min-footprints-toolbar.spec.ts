/**
 * 3.2: Min footprints sits in the toolbar's Filter group, always on show: its value, that 5 is the default, and
 * how many reads it hides in view. One click opens the setting (threshold, Reset to default, All reads, including
 * uncalled, auto-relax). The count is checked against the reads themselves (rows with every read minus rows at
 * the threshold), not against the field the badge reads.
 *
 * Pinned to the tracked NAPA demo BAM (chr19:47514000-47518000).
 */
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const store = (page: Page) => page.evaluate(() => {
  const s = (window as any).__FIBERBROWSER_STORE__.getState();
  return { minFootprints: s.minFootprints, relaxed: s.minFootprintsRelaxed, autoRelax: s.minFootprintsAutoRelax };
});
const idle = (page: Page) => expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);

async function open(page: Page, baseUrl: string, width = 1440) {
  await page.setViewportSize({ width, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
  });
  await page.goto(baseUrl);
  await page.waitForFunction(() => (window as any).__FIBERBROWSER_STORE__?.getState().datasets.length > 0);
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await idle(page);
  return page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().datasets[0].id as string);
}

/** Reads in view at a Min footprints value, from an unsampled load. */
async function rows(page: Page, baseUrl: string, datasetId: string, minFootprints: number): Promise<number> {
  const params = new URLSearchParams({ chrom: REGION.chrom, start: String(REGION.start), end: String(REGION.end),
    dataset_id: datasetId, min_footprints: String(minFootprints), max_reads: '100000',
    ...(minFootprints === -1 ? { hide_uncalled: 'false' } : {}) });
  const res = await page.request.get(`${baseUrl}/api/reads/compact?${params}`);
  expect(res.ok()).toBe(true);
  const body = await res.json();
  return body.total_in_scope ?? body.working_count ?? body.reads.length;
}

test('the toolbar shows Min footprints, its default and the reads it hides; changing it updates reads and count', async ({ server, page }) => {
  test.setTimeout(240_000);
  const datasetId = await open(page, server.baseUrl);
  const all = await rows(page, server.baseUrl, datasetId, -1);
  const atDefault = await rows(page, server.baseUrl, datasetId, 5);
  const at10 = await rows(page, server.baseUrl, datasetId, 10);
  expect(all - atDefault).toBeGreaterThan(0);

  // On show without opening anything, as an active filter marked as the default.
  const chip = page.getByTestId('min-footprints-chip');
  await expect(chip).toBeVisible();
  await expect(page.getByTestId('toolbar-group-filter').getByTestId('min-footprints-chip')).toBeVisible();
  await expect(page.getByTestId('min-footprints-chip-value')).toHaveText('Min footprints 5');
  await expect(page.getByTestId('min-footprints-chip-note')).toHaveText('(default)');
  const badge = page.getByTestId('min-footprints-badge');
  await expect(badge).toHaveText(`${(all - atDefault).toLocaleString('en-US')} of ${all.toLocaleString('en-US')} hidden`, { timeout: 60_000 });
  // On screen at 1440 px: the short form (the tooltip and the popover say of how many).
  await expect(badge).toHaveText(`${(all - atDefault).toLocaleString('en-US')} hidden`, { useInnerText: true });
  await expect(chip).toHaveAttribute('title', new RegExp(`Counted over all ${all.toLocaleString('en-US')} reads in view`));
  // A pan keeps the count on show while the new view is counted (no flicker).
  const seen = await page.evaluate(async () => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const { chrom, start, end } = s;
    const misses: number[] = [];
    const t0 = performance.now();
    s.setViewport(chrom, start + 200, end + 200);
    while (performance.now() - t0 < 3000) {
      if (!document.querySelector('[data-testid="min-footprints-badge"]')) misses.push(Math.round(performance.now() - t0));
      await new Promise(r => setTimeout(r, 25));
    }
    s.setViewport(chrom, start, end);
    return misses;
  });
  expect(seen, 'the badge never left the toolbar during a pan').toEqual([]);
  await idle(page);
  // The Python twin counts the same.
  const py = await (await page.request.get(`${server.baseUrl}/api/reads/min_footprints_hidden?${new URLSearchParams({
    chrom: REGION.chrom, start: String(REGION.start), end: String(REGION.end), min_footprints: '5' })}`)).json();
  expect(py.hidden_reads).toBe(all - atDefault);
  expect(py.default_min_footprints).toBe(5);

  // One click: threshold, default, Reset, All reads, auto-relax and what it does.
  await chip.click();
  const pop = page.getByTestId('min-footprints-popover');
  await expect(pop).toBeVisible();
  await expect(pop.getByTestId('min-footprints-help')).toContainText('Hides reads with fewer footprint calls');
  await expect(pop.getByTestId('min-footprints-default')).toHaveText('Default: 5');
  await expect(pop.getByTestId('min-footprints-reset')).toBeDisabled();
  await expect(pop.getByTestId('min-footprints-auto-relax').locator('input')).toBeChecked();

  // 10: the reads reload at 10, and the count follows.
  const reload10 = page.waitForResponse(res => res.url().includes('/api/reads/compact') && new URL(res.url()).searchParams.get('min_footprints') === '10', { timeout: 90_000 });
  await pop.getByTestId('min-footprints-input').fill('10');
  await pop.getByTestId('min-footprints-input').press('Enter');
  await reload10;
  await idle(page);
  await expect(page.getByTestId('min-footprints-chip-value')).toHaveText('Min footprints 10');
  await expect(page.getByTestId('min-footprints-chip-note')).toHaveCount(0);
  await expect(badge).toHaveText(`${(all - at10).toLocaleString('en-US')} of ${all.toLocaleString('en-US')} hidden`, { timeout: 60_000 });
  await expect(pop.getByTestId('min-footprints-reset')).toBeEnabled();

  // The escape hatch: every read, uncalled ones included; nothing hidden.
  const reloadAll = page.waitForResponse(res => res.url().includes('/api/reads/compact') && new URL(res.url()).searchParams.get('hide_uncalled') === 'false', { timeout: 90_000 });
  await pop.getByTestId('min-footprints-all-reads').locator('input').click();
  const payload = await (await reloadAll).json();
  expect(payload.total_in_scope ?? payload.working_count ?? payload.reads.length).toBe(all);
  await idle(page);
  await expect(page.getByTestId('min-footprints-chip-value')).toHaveText('All reads');
  await expect(badge).toHaveText('none hidden', { timeout: 60_000 });
  await expect(page.getByTestId('panel-read-status').first()).not.toContainText('uncalled', { timeout: 30_000 });

  // Leave it, then Reset to default: 5, marked as the default, the first count again.
  await pop.getByTestId('min-footprints-all-reads').locator('input').click();
  await pop.getByTestId('min-footprints-reset').click();
  await idle(page);
  expect((await store(page)).minFootprints).toBe(5);
  await expect(page.getByTestId('min-footprints-chip-note')).toHaveText('(default)');
  await expect(badge).toHaveText(`${(all - atDefault).toLocaleString('en-US')} of ${all.toLocaleString('en-US')} hidden`, { timeout: 60_000 });
});

test('auto-relax is indicated on the control and in its setting', async ({ server, page }) => {
  test.setTimeout(180_000);
  await open(page, server.baseUrl);
  // The demo's reads carry enough calls, so the relax is driven as the read track drives it on short reads.
  // The read track's reload at 0 (3.1.3: display reads name their Min footprints, so 0 rides on the URL).
  const reload0 = page.waitForResponse(res => res.url().includes('/api/reads/compact') && res.status() === 200
    && ['0', null].includes(new URL(res.url()).searchParams.get('min_footprints')), { timeout: 90_000 });
  await page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__;
    s.setState({ minFootprints: 5, minFootprintsAuto: true });
    s.getState().relaxDefaultMinFootprints({ datasetId: s.getState().datasets[0].id, label: 'napa_ddda', hidden: 4873 });
  });
  await reload0;
  await idle(page);
  const chip = page.getByTestId('min-footprints-chip');
  await expect(chip).toHaveAttribute('data-relaxed', 'true');
  await expect(page.getByTestId('min-footprints-chip-value')).toHaveText('Min footprints 0');
  await expect(page.getByTestId('min-footprints-chip-note')).toHaveText('(auto-relaxed from 5)');
  await chip.click();
  await expect(page.getByTestId('min-footprints-relaxed-note')).toContainText('napa_ddda');
  // Turning auto-relax off is a setting the session keeps; Reset brings the default back.
  await page.getByTestId('min-footprints-auto-relax').locator('input').click();
  expect((await store(page)).autoRelax).toBe(false);
  await page.getByTestId('min-footprints-reset').click();
  await expect(chip).toHaveAttribute('data-relaxed', 'false');
  await expect(page.getByTestId('min-footprints-chip-note')).toHaveText('(default)');
});

test('at 900 px the control stays in the row, readable, without opening anything', async ({ server, page }) => {
  test.setTimeout(120_000);
  await open(page, server.baseUrl, 900);
  const chip = page.getByTestId('min-footprints-chip');
  await expect(chip).toBeVisible();
  await expect(page.getByTestId('toolbar-groups-row').getByTestId('toolbar-group-filter')).toBeVisible();
  const more = page.getByTestId('toolbar-groups-more');
  if (await more.count()) expect(await more.getAttribute('data-toolbar-overflow')).not.toContain('filter');
  await expect(page.getByTestId('min-footprints-badge')).toContainText(/ of [0-9,]+ hidden/, { timeout: 60_000 });
  // The popover stays on screen at 900, 1024 and 1280 px.
  for (const width of [900, 1024, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.waitForTimeout(400);
    await chip.click();
    const box = (await page.getByTestId('min-footprints-popover').boundingBox())!;
    expect(box.x, `${width}: popover left edge`).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width, `${width}: popover right edge`).toBeLessThanOrEqual(width);
    await page.keyboard.press('Escape');
  }
  await page.setViewportSize({ width: 900, height: 900 });
  // The sidebar's Read Filters points here.
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', {
    detail: { sectionId: 'view', subsectionId: 'view.advanced' } })));
  await page.getByTestId('min-footprints-sidebar-open').click();
  await expect(page.getByTestId('min-footprints-popover')).toBeVisible();
});
