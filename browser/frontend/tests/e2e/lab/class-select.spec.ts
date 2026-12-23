/**
 * Class selection by right-click (feat/class-select), on the tracked demo BAM with FiberHMM's engines: Find classes
 * (footprint class track), Find NFR variants (NFR track) and the nucleosome panel's Analyse (regularity geometry
 * track) -> right-click one class in each of the three tracks and one row of the nucleosome panel's class list (each
 * joins the one selection, the menu opens; the list's menu has the class actions only; its Remove takes the list's
 * class out again) -> Filter with all of them from
 * the menu (only reads with every class remain; the selected geometry stays selected through the panel's re-analysis)
 * -> undo -> Cluster into combinations from the menu -> the read groups'
 * sizes equal the feature hub's Combinations counts, combination by combination (the hub's Combinations tab).
 *
 * Needs FiberHMM (consensus, accessibility, nuc) on the server's PYTHONPATH. Slow (Find classes); run with
 * FIBERBROWSER_TEST_PORTS set to the port you may use. FIBERBROWSER_E2E_SHOTS=<dir> saves screenshots.
 */
import { test, expect } from '../fixtures/server';
import type { Page } from '@playwright/test';
import { openFindTool } from '../fixtures/panelActions';

test.use({ fixtureBam: 'demo' });

const VIEW = { chrom: 'chr19', start: 47_514_500, end: 47_518_985 };
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` });
}

/** Let the reads redraw and the nucleosome panel finish recomputing (after a filter or a grouping) before a picture. */
async function settle(page: Page): Promise<boolean> {
  await page.waitForLoadState('networkidle').catch(() => undefined);
  const done = await page.getByTestId('nuc-geo-analysing').waitFor({ state: 'detached', timeout: 240_000 }).then(() => true, () => false);
  // the read canvases redraw once the filtered (or grouped) reads have come back
  await expect.poll(() => page.evaluate(() => [...document.querySelectorAll('canvas')]
    .some(c => (c as HTMLCanvasElement).dataset.readTrackReady === 'true')), { timeout: 60_000 }).toBe(true).catch(() => undefined);
  return done;
}

/** Close every analysis panel but `keep` (one panel beside the reads leaves the tracks room). */
async function onlyPanel(page: Page, keep?: string) {
  await page.evaluate(k => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const p of s.panels.filter((x: any) => x.contentType !== 'dataset' && x.contentType !== k)) s.closeAnalysisPanel?.(p.id);
  }, keep);
}

test('class selection: right-click classes in three tracks, Filter all, Cluster into combinations = hub counts', async ({ page, server }) => {
  test.setTimeout(1_800_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  await page.getByTestId('location-search-input').fill(`${VIEW.chrom}:${VIEW.start}-${VIEW.end}`);
  await page.getByTestId('location-search-submit').click();
  await expect.poll(() => store(page, s => `${s.start}-${s.end}`), { timeout: 20_000 }).toBe(`${VIEW.start}-${VIEW.end}`);

  // 1. Footprint classes (Find classes).
  await openFindTool(page, 'footprints');
  await page.getByTestId('consensus-tools').getByTestId('run-lattice-consensus').click();
  await expect.poll(async () => (await page.request.get(`${server.baseUrl}/api/footprint/consensus/jobs`)).json()
    .then((j: any) => j.jobs.some((x: any) => x.status === 'complete')), { timeout: 1_200_000, intervals: [3000] }).toBe(true);
  const fpClass = page.locator('[data-testid^="consensus-family-track-"] g[data-family-id]').first();
  await expect(fpClass).toBeVisible({ timeout: 60_000 });
  await onlyPanel(page);

  // 2. NFR variants.
  await openFindTool(page, 'nfrs');
  const acc = page.getByTestId('accessibility-panel');
  await acc.getByTestId('nfr-find').click();
  await expect(acc.getByTestId('nfr-card').first()).toBeVisible({ timeout: 600_000 });
  const nfrTrack = page.locator('[data-testid^="nfr-feature-track-"]').first();
  await expect(nfrTrack).toBeVisible({ timeout: 30_000 });
  if (await nfrTrack.getByTestId('nfr-feature-fold-all').count()) await nfrTrack.getByTestId('nfr-feature-fold-all').click();
  await onlyPanel(page);

  // 3. Regularity geometries (the nucleosome panel analyses the view on first open).
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('nucleosomes'));
  await expect(page.getByTestId('nuc-job')).toHaveAttribute('data-state', 'complete', { timeout: 600_000 });
  const geoChip = page.locator('[data-testid^="nuc-geo-track-"] [data-testid="nuc-geo-chip"]').first();
  await expect(geoChip).toBeVisible({ timeout: 180_000 });
  // (the geometry track follows the nucleosome panel's analysis: the panel stays open)

  await shot(page, 'e2e_three_tracks');

  // Right-click one class per track: each joins the selection; the menu names the selection.
  await geoChip.click({ button: 'right' });
  const menu = page.getByTestId('track-context-menu');
  await expect(menu).toBeVisible();
  await expect(menu.locator('[data-action="cs:remove"]')).toBeVisible();
  await page.keyboard.press('Escape');
  const variant = nfrTrack.getByTestId('nfr-feature-variant').first();
  await variant.click({ button: 'right' });
  await page.keyboard.press('Escape');
  await fpClass.click({ button: 'right' });
  await expect(menu).toBeVisible();
  await expect.poll(() => store(page, s => [...new Set(s.selectedFeatures.map((f: any) => f.kind))].sort().join(','))).toBe('fp-class,nfr-variant,nuc-geometry');
  await expect(geoChip).toHaveAttribute('data-selected', 'true');
  await expect(variant).toHaveAttribute('data-selected', 'true');
  await expect(page.getByTestId('class-chip')).toHaveCount(3);
  await shot(page, 'e2e_menu_three_classes');
  await page.keyboard.press('Escape');
  // The nucleosome panel's class list: a right-click on a geometry row (one the track did not already select, when
  // there is one) selects it too and opens the class menu with the class actions only.
  const geoRows = page.getByTestId('nuc-geo-row');
  await expect(geoRows.first()).toBeVisible({ timeout: 30_000 });
  const unselected = page.locator('[data-testid="nuc-geo-row"]:not([data-feature-selected])');
  const listRow = (await unselected.count()) ? unselected.first() : geoRows.first();
  const listGeo = (await listRow.getAttribute('data-geometry'))!;
  const before = await store(page, s => s.selectedFeatures.length);
  await listRow.getByTestId('nuc-geo-name').click({ button: 'right' });
  await expect(menu).toBeVisible();
  await expect(menu.locator('[data-action="cs:filter-all"]')).toBeVisible();
  await expect(menu.locator('[data-action^="track:"]')).toHaveCount(0);
  const row = page.locator(`[data-testid="nuc-geo-row"][data-geometry="${listGeo}"]`);
  await expect(row).toHaveAttribute('data-feature-selected', 'true');
  const nSel = await store(page, s => s.selectedFeatures.length);
  expect(nSel).toBeGreaterThanOrEqual(before);
  await shot(page, 'e2e_menu');
  await page.keyboard.press('Escape');
  // cmd-click on the list toggles it (out, then back in), without a menu
  await row.getByTestId('nuc-geo-name').click({ modifiers: ['Meta'] });
  await expect(row).not.toHaveAttribute('data-feature-selected', 'true');
  await expect(menu).toHaveCount(0);
  await row.getByTestId('nuc-geo-name').click({ modifiers: ['Shift'] });
  await expect(row).toHaveAttribute('data-feature-selected', 'true');
  await expect.poll(() => store(page, s => s.selectedFeatures.length)).toBe(nSel);
  const nClasses = await page.getByTestId('class-chip').count();
  expect(nClasses).toBeGreaterThanOrEqual(3);
  await page.getByTestId('class-chip').first().scrollIntoViewIfNeeded();
  await shot(page, 'e2e_selection_bar');
  // The list's class may be nested in a track's geometry (no read carries both): the menu's Remove takes it out again
  // before the three-class Filter.
  if (nSel > before) {
    await row.getByTestId('nuc-geo-name').click({ button: 'right' });
    await expect(menu.locator('[data-action="cs:remove"]')).toBeVisible();
    await menu.locator('[data-action="cs:remove"]').click();
    await expect(row).not.toHaveAttribute('data-feature-selected', 'true');
    await expect(page.getByTestId('class-chip')).toHaveCount(3);
  }
  // The selection bar's options (every parameter, defaults).
  await page.getByTestId('class-select-more').click();
  await page.getByTestId('class-select-menu').locator('[data-action="bar:options"]').click();
  await expect(page.getByTestId('class-select-options')).toBeVisible();
  await expect(page.getByTestId('cs-opt-maxk')).toHaveValue('6');
  await shot(page, 'e2e_selection_options');
  await page.getByTestId('class-select-options').getByRole('button', { name: 'Close the options' }).click();
  await fpClass.click({ button: 'right' });
  await expect(menu).toBeVisible();

  const geoSelected = await store(page, s => { const f = s.selectedFeatures.find((x: any) => x.kind === 'nuc-geometry'); return { id: f.id as string, label: f.label as string }; });
  // Filter: reads with all three classes.
  await menu.locator('[data-action="cs:filter-all"]').click();
  await expect.poll(() => store(page, s => Object.values(s.filteredReadIds ?? {}).some(v => v != null)), { timeout: 60_000 }).toBe(true);
  const kept = await store(page, s => Object.values(s.filteredReadIds).reduce((n: number, v: any) => n + (v ? v.size : 0), 0));
  await settle(page);
  // The nucleosome panel re-analysed the filtered reads: the selected geometry stays selected (in the bar as a chip, or
  // under "not here" when the new analysis did not find it again), never dropped.
  // (found again within the tolerance it follows the new analysis; not found again it is kept as it was, marked)
  const geoNow = await store(page, s => s.selectedFeatures.filter((f: any) => f.kind === 'nuc-geometry').map((f: any) => ({ id: f.id as string, label: f.label as string })));
  expect(geoNow, `the geometry selected before the filter (${geoSelected.label})`).toHaveLength(1);
  const geoShown = (await page.locator(`[data-testid="class-chip"][data-class="${geoNow[0].label}"]`).count()) > 0
    || ((await page.getByTestId('class-chip-elsewhere').getAttribute('title', { timeout: 2000 }).catch(() => null)) ?? '').includes(geoNow[0].label);
  expect(geoShown, 'the geometry is still in the selection bar').toBe(true);
  console.log(`geometry after Filter (all): ${await store(page, s => s.selectedFeatures.find((f: any) => f.kind === 'nuc-geometry')?.notHere ? 'not here' : 'available')}`);
  await shot(page, 'e2e_filtered_all');
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().undo());
  await expect.poll(() => store(page, s => Object.values(s.filteredReadIds ?? {}).every(v => v == null))).toBe(true);

  // Cluster into combinations from the right-click menu.
  await fpClass.click({ button: 'right' });
  await expect(menu).toBeVisible();
  await expect(menu.locator('[data-action="cs:cluster"]')).toBeEnabled();
  await menu.locator('[data-action="cs:cluster"]').click();
  await expect.poll(() => store(page, s => Object.keys(Object.values(s.clusterGroupLabels ?? {})[0] ?? {}).length), { timeout: 120_000 }).toBeGreaterThan(1);
  const groups = await store(page, s => {
    const key = Object.keys(s.clusterGroupLabels)[0];
    const labels = s.clusterGroupLabels[key];
    const counts: Record<string, number> = {};
    for (const g of Object.values(s.clusterAssignments[key] ?? {}) as number[]) counts[labels[g]] = (counts[labels[g]] ?? 0) + 1;
    return counts;
  });
  // The nucleosome panel recomputes for the new read groups: let it settle before the picture (recorded, not asserted).
  const settled = await settle(page);
  test.info().annotations.push({ type: 'nuc-panel-after-cluster', description: settled ? 'settled' : 'still computing after 240 s' });
  console.log(`nuc panel after cluster: ${settled ? 'settled' : 'still computing after 240 s'}`);
  await shot(page, 'e2e_clustered');

  // The hub's Combinations tab: the same counts, combination by combination; the all-present row = Filter all.
  await page.getByTestId('class-select-quantify').click();
  await expect(page.getByTestId('hub-combos-table')).toBeVisible({ timeout: 60_000 });
  const rows = page.getByTestId('hub-combo-row');
  await expect.poll(() => rows.count(), { timeout: 60_000 }).toBeGreaterThan(0);
  const hub: Record<string, number> = {};
  for (let i = 0; i < await rows.count(); i++) {
    const label = (await rows.nth(i).getAttribute('data-combo'))!;
    hub[label] = Number((await rows.nth(i).getByTestId('hub-combo-count').first().textContent())!.replace(/,/g, ''));
  }
  for (const [label, n] of Object.entries(hub)) if (n > 0) expect(groups[label], label).toBe(n);
  const allKey = await rows.evaluateAll(rs => (rs as HTMLElement[]).find(r => !r.dataset.key!.includes('0'))?.dataset.combo ?? null);
  if (allKey) expect(hub[allKey]).toBe(kept);
  const notCovered = Number((await page.getByTestId('hub-combos-notcovered').first().textContent())!.replace(/,/g, ''));
  expect(groups['Not covered'] ?? 0).toBe(notCovered);
  await shot(page, 'e2e_hub_combinations');
  expect(errors).toEqual([]);
});
