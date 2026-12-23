/**
 * One selection (HUB_32 P2), on the demo BAM:
 * - a hub row click is a class pick: it joins `selectedFeatures`, the selection bar and the tray show it; a plain
 *   click replaces the selection, shift adds;
 * - a hit without per-read states is "selected, not combinable" (tray chip; Cluster's group count leaves it out);
 *   selected peaks stay a selection of their own ("+N peaks");
 * - Python: feature_selection through /api/jupyter/settings selects, the tab reports it back, an empty replace clears;
 * - with the hub workspace flag off, the docked hit list selects into the same selection.
 * Screenshots at 1440×900 when FIBERBROWSER_E2E_SHOTS is set.
 */
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, name: string) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' }); };

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;
const kinds = (page: Page) => store(page, s => s.selectedFeatures.map((f: any) => f.kind).join(','));

async function open(page: Page, baseUrl: string, hubFlag: boolean) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(flag => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    // Both ways, over the run's default (FIBERBROWSER_E2E_HUB_FLAG=1 turns it on where nothing is stored).
    localStorage.setItem('fiberbrowser_hub_workspace_off', flag ? 'on' : 'off');
  }, hubFlag);
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
  await page.evaluate(() => { if ((window as any).__FIBERBROWSER_STORE__.getState().getAllPeaks().length < 2) (window as any).fiberbrowserCommand?.('scan-peaks'); });
  await expect.poll(() => store(page, s => s.getAllPeaks().length), { timeout: 60_000 }).toBeGreaterThan(1);
}

/** Two footprint classes as a right-click on the class track selects them. */
async function selectTwoClasses(page: Page) {
  await page.evaluate((r: typeof REGION) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const ds = s.datasets[0].id;
    s.setSelectedFeatures([
      { kind: 'fp-class', source: 'e2e-run', id: '3', datasetId: ds, chrom: r.chrom, start: r.start + 200, end: r.start + 240, label: 'Class 3', colour: '#f97316' },
      { kind: 'fp-class', source: 'e2e-run', id: '7', datasetId: ds, chrom: r.chrom, start: r.start + 900, end: r.start + 950, label: 'Class 7', colour: '#8b5cf6' },
    ]);
  }, REGION);
}

test('one selection: hub rows, the tray, not combinable, +N peaks and Python select / read back / clear', async ({ server, page }) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl, true);
  await selectTwoClasses(page);

  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  await hub.getByTestId('hub-nav-sets').click();
  const peakRows = hub.locator('[data-testid="hub-row"][data-type="peaks.peak"]');
  await expect(peakRows.first()).toBeVisible({ timeout: 60_000 });
  const tray = hub.getByTestId('hub-tray');
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('2 classes');

  // Shift-click a peak row: it joins the one selection (the toolbar's list, the tray's chips).
  await peakRows.first().click({ modifiers: ['Shift'] });
  await expect(peakRows.first()).toHaveAttribute('data-selected', 'true');
  await expect.poll(() => kinds(page)).toBe('fp-class,fp-class,peaks-peak');
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('3 classes');
  await expect(tray.getByTestId('hub-tray-cluster')).toContainText('8 groups');
  await expect(tray.getByTestId('hub-tray-hits')).toContainText('3 hits');

  // A hit without per-read states: selected, not combinable (the group count stays 2^3).
  await page.evaluate((r: typeof REGION) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    s.setFeatureHub((h: any) => ({ selected: [...h.selected, { setId: 'hub:0123456789abcdef:mark', hitId: 'm1', typeId: 'mark.site', chrom: r.chrom,
      start: r.start + 500, end: r.start + 520, anchor: r.start + 510, label: 'Mark 1', datasets: [s.datasets[0].id], hasStates: false }] }));
  }, REGION);
  await expect(tray.getByTestId('hub-tray-not-combinable')).toHaveText('+1 not combinable');
  await expect(tray.getByTestId('hub-tray-cluster')).toContainText('8 groups');
  await expect(tray.getByTestId('hub-tray-hits')).toContainText('4 hits');
  // Selected peaks: a selection of their own, shown beside it.
  await page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    s.replacePeakSelection(s.getAllPeaks().slice(0, 2).map((p: any) => p.index));
  });
  await expect(tray.getByTestId('hub-tray-peaks')).toHaveText('+2 peaks');
  await page.waitForLoadState('networkidle').catch(() => undefined);
  await shot(page, 'p2_tray_one_selection');

  // Back to the reads: the selection bar shows the same selection.
  await page.keyboard.press('Escape');
  await expect(hub).toHaveCount(0);
  await expect(page.getByTestId('class-chip')).toHaveCount(3);
  await expect(page.getByTestId('class-chip-elsewhere')).toHaveAttribute('title', /not combinable/);
  await shot(page, 'p2_selection_bar');

  // A plain click on a row: that hit alone.
  await page.keyboard.press('h');
  await hub.getByTestId('hub-nav-sets').click();
  await expect(peakRows.nth(1)).toBeVisible({ timeout: 60_000 });
  await peakRows.nth(1).click();
  await expect.poll(() => kinds(page)).toBe('peaks-peak');
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('1 class');
  await page.keyboard.press('Escape');

  // Python: select a class (its refs), read it back, clear it (the peaks stay).
  const ds = await store(page, s => s.datasets[0].id as string);
  const ref = { kind: 'fp-class', source: 'e2e-run', id: '3', dataset_id: ds, chrom: REGION.chrom, start: REGION.start + 200, end: REGION.start + 240, label: 'Class 3' };
  const post = (body: unknown) => page.request.post(`${server.baseUrl}/api/jupyter/settings`, { data: body });
  expect((await post({ feature_selection: { mode: 'replace', refs: [ref] } })).ok()).toBe(true);
  await expect.poll(() => kinds(page), { timeout: 20_000 }).toBe('fp-class');
  await expect.poll(async () => {
    const settings = (await (await page.request.get(`${server.baseUrl}/api/jupyter/settings`)).json()).settings;
    return (settings?.hub?.selection?.refs ?? []).map((r: any) => `${r.kind}:${r.id}`).join(',');
  }, { timeout: 30_000 }).toBe('fp-class:3');
  expect((await post({ feature_selection: { mode: 'replace', refs: [] } })).ok()).toBe(true);
  await expect.poll(() => store(page, s => s.selectedFeatures.length), { timeout: 20_000 }).toBe(0);
  expect(await store(page, s => s.selectedPeaks.size)).toBe(2);
  expect(errors).toEqual([]);
});

test('one selection with the hub workspace flag off: a docked hit-list click selects into the selection bar', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl, false);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
  const panel = page.getByTestId('hub-panel');
  await expect(panel).toBeVisible();
  const peakRows = panel.locator('[data-testid="hub-row"][data-type="peaks.peak"]');
  await expect(peakRows.first()).toBeVisible({ timeout: 60_000 });
  await peakRows.first().click();
  await expect(peakRows.first()).toHaveAttribute('data-selected', 'true');
  await expect.poll(() => kinds(page)).toBe('peaks-peak');
  await expect(page.getByTestId('class-chip')).toHaveCount(1);
  await expect(panel.getByTestId('hub-selected-count')).toHaveText('1 selected');
  // A class picked in the tracks joins the same list; the hit list's count follows.
  await page.evaluate((r: typeof REGION) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    s.setSelectedFeatures([...s.selectedFeatures, { kind: 'fp-class', source: 'e2e-run', id: '3', datasetId: s.datasets[0].id, chrom: r.chrom,
      start: r.start + 200, end: r.start + 240, label: 'Class 3', colour: '#f97316' }]);
  }, REGION);
  await expect(panel.getByTestId('hub-selected-count')).toHaveText('2 selected');
  await expect(page.getByTestId('class-chip')).toHaveCount(2);
  await page.waitForLoadState('networkidle').catch(() => undefined);
  await shot(page, 'p2_flag_off_docked');
  expect(errors).toEqual([]);
});
