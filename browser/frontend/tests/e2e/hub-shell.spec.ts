/**
 * The 3.2 Feature hub shell (HUB_32 P3), with the hub workspace flag on:
 * - H opens the full-window hub on the Overview: left navigation by section (Overview; SETS; COMPARE; APPLY;
 *   Scan… / Open scan… at the foot), the tab, the selection tray with the class selection;
 * - every section navigates (hub-nav-<id> → hub-tab-<id>);
 * - Esc and H keep the locus and the selection;
 * - docked beside the reads: the compact strip (Sets · Compare + sub-strip) and the Compare in Hub card;
 * - on a meta-locus the hub is offered; All feature sets and Associate say why they are disabled, Combinations works;
 * - screenshots at 1440×900 with real footprint classes (Find classes on the demo) when FIBERBROWSER_E2E_SHOTS is set.
 */
import { writeFileSync } from 'node:fs';
import { test, expect, DEMO_FIXTURE, panelButton } from './fixtures/server';
import { pinHubFlag } from './fixtures/panelActions';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
// animations: 'disabled' finishes CSS transitions (a tab's colour change) before the picture.
const shot = async (page: Page, name: string) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' }); };

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function open(page: Page, baseUrl: string) {
  await page.setViewportSize({ width: 1440, height: 900 });
  // Never a native dialog: Open scan… is not clicked, and a stray pick_file is answered here.
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
}

const view = (page: Page) => store(page, s => `${s.chrom}:${Math.round(s.start)}-${Math.round(s.end)}`);
const selection = (page: Page) => store(page, s => s.selectedFeatures.map((f: any) => `${f.kind}:${f.id}`).join(','));

test('hub shell: Overview, every section, the tray with the class selection, H/Esc keep locus and selection, docked strip', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl);
  await page.evaluate((r: typeof REGION) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    s.setViewport(r.chrom, r.start, r.end);
    // Two footprint classes in the selection (as a right-click on the class track adds them), one on another chromosome.
    const ds = s.datasets[0].id;
    s.setSelectedFeatures([
      { kind: 'fp-class', source: 'e2e-run', id: '3', datasetId: ds, chrom: r.chrom, start: r.start + 200, end: r.start + 240, label: 'Class 3', colour: '#f97316' },
      { kind: 'fp-class', source: 'e2e-run', id: '7', datasetId: ds, chrom: r.chrom, start: r.start + 900, end: r.start + 950, label: 'Class 7', colour: '#8b5cf6' },
      { kind: 'fp-class', source: 'e2e-run', id: '9', datasetId: ds, chrom: 'chrOther', start: 10, end: 50, label: 'Class 9', colour: '#0ea5e9' },
    ]);
  }, REGION);
  const locus = await view(page);
  const selected = await selection(page);
  const refs = await store(page, s => s.selectedFeatures);

  // H: the full-window hub opens on the Overview.
  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  await expect(hub.getByTestId('hub-panel')).toHaveAttribute('data-hub-mode', 'full');
  await expect(hub.getByTestId('hub-nav-overview')).toHaveAttribute('aria-current', 'page');
  await expect(hub.getByTestId('hub-overview-strip')).toContainText('1 · Pool');
  await expect(hub.getByTestId('hub-overview-map')).toBeVisible();
  await expect(hub.getByTestId('hub-overview-compare-combos')).toBeVisible();
  // The tray: the class selection as chips, a line per class, +1 not here.
  const tray = hub.getByTestId('hub-tray');
  await expect(tray.getByTestId('hub-tray-chip')).toHaveCount(2);
  await expect(tray.getByTestId('hub-tray-elsewhere')).toContainText('+1 not here');
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('2 classes');
  await expect(tray.getByTestId('hub-tray-cluster')).toContainText('4 groups');
  await expect(hub.getByTestId('hub-scan')).toBeVisible();
  await expect(hub.getByTestId('hub-open-scan')).toBeVisible();

  // Every section.
  for (const id of ['sets', 'combos', 'assoc', 'overlay']) {
    await hub.getByTestId(`hub-nav-${id}`).click();
    await expect(hub.getByTestId(`hub-tab-${id}`)).toBeVisible();
    await expect(hub.getByTestId(`hub-tab-${id}`)).toHaveAttribute('data-panel-content-type', `hub-${id}`);
    await expect(hub.getByTestId(`hub-nav-${id}`)).toHaveAttribute('aria-current', 'page');
  }
  await expect(hub.getByTestId('hub-tab-overlay').getByTestId('hub-tab-refusal')).toHaveCount(0);
  await hub.getByTestId('hub-nav-sets').click();
  await expect(hub.getByTestId('hub-sets')).toBeVisible();
  await expect(hub.getByTestId('hub-scans')).toBeAttached();
  await expect(hub.getByTestId('hub-scan-path')).toBeVisible();
  // The tray's Compare shortcut opens Combinations.
  await tray.getByTestId('hub-tray-compare-combos').click();
  await expect(hub.getByTestId('hub-tab-combos')).toBeVisible();
  // A chip's × removes that class from the one selection (the toolbar's bar shows the same).
  await tray.getByTestId('hub-tray-chip-remove').first().click();
  await expect.poll(() => selection(page)).toBe(selected.split(',').slice(1).join(','));
  await page.evaluate(r => (window as any).__FIBERBROWSER_STORE__.getState().setSelectedFeatures(r), refs);
  await expect.poll(() => selection(page)).toBe(selected);

  // Esc and H: the locus and the selection are kept, and the hub reopens on its tab.
  await page.keyboard.press('Escape');
  await expect(hub).toHaveCount(0);
  expect(await view(page)).toBe(locus);
  expect(await selection(page)).toBe(selected);
  await expect(page.getByTestId('feature-selection-chip')).toBeVisible();
  await page.keyboard.press('h');
  await expect(hub).toBeVisible();
  await expect(hub.getByTestId('hub-tab-combos')).toBeVisible();
  expect(await view(page)).toBe(locus);
  await page.keyboard.press('h');
  await expect(hub).toHaveCount(0);
  expect(await selection(page)).toBe(selected);

  // Docked: the compact strip, Compare's sub-strip, the Compare in Hub card.
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
  const docked = page.getByTestId('hub-panel');
  await expect(docked).toHaveAttribute('data-hub-mode', 'docked');
  await expect(page.locator('[data-analysis-tab="sets"]').first()).toBeVisible();
  await expect(page.locator('[data-analysis-tab="compare"]').first()).toBeVisible();
  await expect(page.getByTestId('hub-strip-compare')).toBeVisible();
  await expect(page.getByTestId('hub-tab-combos')).toHaveAttribute('data-hub-host', 'docked');
  await page.getByTestId('hub-strip-compare').locator('[data-analysis-tab="assoc"]').click();
  await expect(page.getByTestId('hub-tab-assoc')).toBeVisible();
  await page.locator('[data-analysis-tab="sets"]').first().click();
  await expect(page.getByTestId('hub-tab-sets')).toBeVisible();
  await expect(page.locator('[data-analysis-tab="sets"]').first()).toHaveAttribute('aria-current', 'page');
  await expect(page.getByTestId('hub-docked-compare-card')).toContainText('FP3 · FP7');
  await page.getByTestId('hub-docked-open-full').click();
  await expect(hub).toBeVisible();
  await expect(hub.getByTestId('hub-tab-sets')).toBeVisible();
  await expect(page.getByTestId('hub-docked-placeholder')).toBeVisible();
  await page.keyboard.press('Escape');
  expect(errors).toEqual([]);
});

/** A BED of sites tiled over the demo region (both strands), plus one far site so the pool is built fresh. */
function demoBed(path: string, region: { chrom: string; start: number; end: number }): void {
  const lines: string[] = [];
  for (let i = 0, x = region.start + 600; x < region.end - 600; i++, x += 250) lines.push(`${region.chrom}\t${x}\t${x + 1}\tsite${i}\t0\t${i % 2 ? '-' : '+'}`);
  const far = 1_000_000 + Math.floor(Math.random() * 1_000_000);
  lines.push(`${region.chrom}\t${region.end + far}\t${region.end + far + 1}\tfar\t0\t+`);
  writeFileSync(path, `${lines.join('\n')}\n`);
}

test('hub shell on a meta-locus: offered; All feature sets and Associate say why they are disabled, Combinations works', async ({ server, page }, info) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl);
  const bed = info.outputPath('hub_sites.bed');
  demoBed(bed, server.defaultRegion!);
  await page.keyboard.press('ControlOrMeta+k');
  await page.getByTestId('command-palette-input').fill('meta-locus');
  await page.locator('[role="option"][data-palette-item="cmd:open-meta-locus"]').click();
  await expect(page.getByTestId('meta-locus-dialog')).toBeVisible();
  await page.getByTestId('meta-locus-bed').fill(bed);
  await page.getByTestId('meta-locus-flank').fill('1500');
  await page.getByTestId('meta-locus-count').fill('200');
  await page.getByTestId('meta-locus-open').click();
  await expect.poll(() => store(page, s => String(s.chrom)), { timeout: 60_000 }).toMatch(/^meta:/);
  await expect(page.getByTestId('meta-locus-progress')).toHaveCount(0, { timeout: 120_000 });

  // The hub is offered on the meta contig (flag on): its launcher is there, and it opens docked.
  await expect.poll(() => panelButton(page, 'feature-hub').count()).toBeGreaterThan(0);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
  await expect(page.getByTestId('hub-panel')).toHaveAttribute('data-hub-mode', 'docked');
  // (Docked, the hub opens on its first Find tab, Footprint classes, which runs there; P4.)
  await expect(page.getByTestId('hub-tab-footprints').getByTestId('hub-tab-refusal')).toHaveCount(0);
  await page.locator('[data-analysis-tab="sets"]').first().click();
  await expect(page.getByTestId('hub-tab-sets').getByTestId('hub-tab-refusal')).toContainText('real genome coordinates');

  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  await hub.getByTestId('hub-nav-overview').click();      // (the docked strip above left it on Sets)
  await expect(hub.getByTestId('hub-overview-map-meta')).toBeVisible();
  for (const id of ['sets', 'assoc']) {
    const nav = hub.getByTestId(`hub-nav-${id}`);
    await expect(nav).toHaveAttribute('data-disabled', 'true');
    await expect(nav).toHaveAttribute('title', /real genome coordinates/);
    await nav.click();
    await expect(hub.getByTestId(`hub-tab-${id}`).getByTestId('hub-tab-refusal')).toContainText('Not on a meta-locus');
  }
  await expect(hub.getByTestId('hub-nav-combos')).not.toHaveAttribute('data-disabled', 'true');
  await hub.getByTestId('hub-nav-combos').click();
  await expect(hub.getByTestId('hub-tab-combos')).toBeVisible();
  await expect(hub.getByTestId('hub-tab-combos').getByTestId('hub-tab-refusal')).toHaveCount(0);
  await shot(page, 'p3_meta_locus_sets_disabled');
  await page.keyboard.press('Escape');
  expect(errors).toEqual([]);
});

const VIEW = { chrom: 'chr19', start: 47_514_500, end: 47_518_985 };

test('hub shell screenshots at 1440×900 with real footprint classes (Overview, Sets, Combinations, Associate, docked strip)', async ({ server, page }) => {
  test.skip(!SHOTS, 'set FIBERBROWSER_E2E_SHOTS to a folder to capture the screenshots');
  test.setTimeout(1_500_000);
  await open(page, server.baseUrl);
  await page.evaluate(v => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(v.chrom, v.start, v.end), VIEW);
  await expect.poll(() => store(page, s => `${s.start}-${s.end}`), { timeout: 20_000 }).toBe(`${VIEW.start}-${VIEW.end}`);
  // Find classes, then right-click two classes on the class track (the selection the tray shows).
  await panelButton(page, 'footprint-analysis').first().click();
  await page.getByTestId('consensus-tools').getByTestId('run-lattice-consensus').click();
  await expect.poll(async () => (await page.request.get(`${server.baseUrl}/api/footprint/consensus/jobs`)).json()
    .then((j: any) => j.jobs.some((x: any) => x.status === 'complete')), { timeout: 1_200_000, intervals: [3000] }).toBe(true);
  const families = page.locator('[data-testid^="consensus-family-track-"] g[data-family-id]');
  await expect(families.first()).toBeVisible({ timeout: 60_000 });
  const n = await families.count();
  for (const i of [0, Math.min(n - 1, 2)].filter((x, j, a) => a.indexOf(x) === j)) {
    await families.nth(i).click({ button: 'right' });
    await page.keyboard.press('Escape');
  }
  await expect.poll(() => store(page, s => s.selectedFeatures.length)).toBeGreaterThan(0);

  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub.getByTestId('hub-overview')).toBeVisible();
  await page.waitForLoadState('networkidle').catch(() => undefined);
  await shot(page, 'p3_overview');
  await hub.getByTestId('hub-nav-sets').click();
  await expect(hub.getByTestId('hub-sets')).toBeVisible();
  await page.waitForLoadState('networkidle').catch(() => undefined);
  await shot(page, 'p3_sets');
  await hub.getByTestId('hub-nav-combos').click();
  await expect(hub.getByTestId('hub-combos-table').or(hub.getByTestId('hub-tab-combos'))).toBeVisible({ timeout: 120_000 });
  await expect(hub.getByTestId('hub-combos-table')).toBeVisible({ timeout: 120_000 }).catch(() => undefined);
  await shot(page, 'p3_combinations');
  await hub.getByTestId('hub-nav-assoc').click();
  await expect(hub.getByTestId('hub-tab-assoc')).toBeVisible();
  await shot(page, 'p3_associate');
  await page.keyboard.press('Escape');
  await page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const p of s.panels.filter((x: any) => x.contentType !== 'dataset')) s.closeAnalysisPanel?.(p.id);
    s.openAnalysisPanel('feature-hub');
  });
  await expect(page.getByTestId('hub-panel')).toHaveAttribute('data-hub-mode', 'docked');
  const hubPanel = page.locator('[data-panel-content-type="feature-hub"]');
  await hubPanel.locator('[data-analysis-tab="sets"]').first().click();
  await expect(hubPanel.locator('[data-analysis-tab="sets"]').first()).toHaveAttribute('aria-current', 'page');
  await page.waitForLoadState('networkidle').catch(() => undefined);
  await shot(page, 'p3_docked_strip');
});
