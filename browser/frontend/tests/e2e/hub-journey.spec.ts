/**
 * The 3.2 Feature hub journey (HUB_32 P8), on the tracked demo BAM with the hub workspace on by default (nothing set):
 * open the demo -> H -> Find › Footprint classes: Find classes -> Esc, right-click a class on its track (the one
 * selection) -> H -> Find › Nucleosomes: right-click a geometry in its class list -> Find › State rules: run, select a
 * state at a TSS -> three kinds in the one selection (fp-class, nuc-geometry, state-rule) -> Compare › Combinations
 * (every selected class a column, the rows sum to the reads) -> Compare › Differential (the selection's features, A
 * against B = two selected classes' read groups) -> the tray's Filter -> Esc -> H.
 * Locus, selection and filter survive both ways (hub -> browser -> hub).
 *
 * Slow (Find classes and the nucleosome analysis run on the demo). FIBERBROWSER_E2E_SHOTS=<dir> saves screenshots.
 */
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { pinHubFlag } from './fixtures/panelActions';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, name: string) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' }); };
const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

// Two neutral genes (one per strand) so State rules has TSS anchors in view.
const GENES = [
  { id: 'GENEP', name: 'GENEP', chrom: 'chr19', start: 47_515_400, end: 47_517_400, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GENEM', name: 'GENEM', chrom: 'chr19', start: 47_515_000, end: 47_517_900, strand: '-', biotype: 'protein_coding', exons: [] },
];

const locus = (page: Page) => store(page, s => `${s.chrom}:${Math.round(s.start)}-${Math.round(s.end)}`);
const selection = (page: Page) => store(page, s => s.selectedFeatures.map((f: any) => `${f.kind}:${f.id}`).sort().join(','));
const kinds = (page: Page) => store(page, s => [...new Set(s.selectedFeatures.map((f: any) => f.kind))].sort().join(','));
const filtered = (page: Page) => store(page, s => Object.values(s.filteredReadIds ?? {}).filter(v => v != null).map((v: any) => v.size).join(','));

test('hub journey: Find classes, right-click three kinds, H, Combinations, Filter, Esc; locus, selection and filter survive both ways', async ({ server, page }) => {
  test.setTimeout(1_800_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const refused: string[] = [];
  page.on('response', r => { if (r.status() === 403) refused.push(`${r.request().method()} ${new URL(r.url()).pathname}`); });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
  // 3.2: the hub is on with nothing set; the Find panels and Transcription have no rail tiles.
  await expect(page.getByTestId('workspace-hub')).toBeVisible();
  for (const id of ['footprint-analysis', 'nucleosomes', 'transcription-state']) await expect(page.getByTestId(`panel-rail-${id}`)).toHaveCount(0);
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await page.waitForLoadState('networkidle');
  const addGenes = () => page.evaluate(genes => (window as any).__FIBERBROWSER_STORE__.getState().setGenes(genes), GENES);
  await addGenes();
  await page.waitForTimeout(1500);
  if ((await store(page, s => s.genes.length)) !== 2) await addGenes();
  await expect.poll(() => store(page, s => s.genes.length)).toBe(2);
  const where = await locus(page);

  // 1. H -> Find › Footprint classes: Find classes on the pooled reads.
  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  await hub.getByTestId('hub-nav-footprints').click();
  const fpTab = hub.getByTestId('hub-tab-footprints');
  await expect(fpTab.locator('[data-panel-content-type="footprint-analysis"]')).toBeVisible();
  // This run's job (the server may already hold a finished job from an earlier spec): a new id, complete.
  const jobs = async () => (await (await page.request.get(`${server.baseUrl}/api/footprint/consensus/jobs`)).json()).jobs as Array<{ job_id: string; status: string }>;
  const before = new Set((await jobs()).map(j => j.job_id));
  await fpTab.getByTestId('consensus-tools').getByTestId('run-lattice-consensus').click();
  // Done: this run's new job is complete, or (a run reused from the cache) nothing is running and the tab shows its
  // class table.
  await expect.poll(async () => {
    const now = await jobs();
    if (now.some(j => !before.has(j.job_id) && j.status === 'complete')) return true;
    const running = now.some(j => ['queued', 'running', 'cancelling'].includes(j.status));
    return !running && (await fpTab.getByTestId('recaller-save').count()) > 0;
  }, { timeout: 1_200_000, intervals: [3000] }).toBe(true);
  await shot(page, 'journey_1_find_classes');

  // 2. Esc -> right-click a class on its track: it joins the one selection, the class menu opens.
  await page.keyboard.press('Escape');
  await expect(hub).toHaveCount(0);
  const fpClass = page.locator('[data-testid^="consensus-family-track-"] g[data-family-id]').first();
  await expect(fpClass).toBeVisible({ timeout: 300_000 });
  await fpClass.click({ button: 'right' });
  const menu = page.getByTestId('track-context-menu');
  await expect(menu).toBeVisible();
  await page.keyboard.press('Escape');
  await expect.poll(() => kinds(page)).toBe('fp-class');

  // 3. H -> Find › Nucleosomes: right-click a geometry in its class list.
  await page.keyboard.press('h');
  await expect(hub).toBeVisible();
  await hub.getByTestId('hub-nav-nucleosomes').click();
  const nucTab = hub.getByTestId('hub-tab-nucleosomes');
  await expect(nucTab.locator('[data-panel-content-type="nucleosomes"]')).toBeVisible();
  await expect(nucTab.getByTestId('nuc-job')).toHaveAttribute('data-state', 'complete', { timeout: 900_000 });
  const geoRow = nucTab.getByTestId('nuc-geo-row').first();
  await expect(geoRow).toBeVisible({ timeout: 240_000 });
  await geoRow.getByTestId('nuc-geo-name').click({ button: 'right' });
  await expect(menu).toBeVisible();
  await page.keyboard.press('Escape');
  await expect.poll(() => kinds(page)).toBe('fp-class,nuc-geometry');
  await shot(page, 'journey_2_nucleosomes');

  // 4. Find › State rules: run on the genes in view, select a state at a TSS.
  await hub.getByTestId('hub-nav-state-rules').click();
  const srTab = hub.getByTestId('hub-tab-state-rules');
  // (an annotation refetch during the finds may have replaced the two genes: put them back, as the start did)
  await expect.poll(async () => {
    if ((await store(page, s => s.genes.length)) !== 2) await addGenes();
    return srTab.getByTestId('sr-anchors').textContent();
  }, { timeout: 30_000, intervals: [1000] }).toContain('2 genes in view');
  await srTab.getByTestId('sr-run').click();
  await expect(srTab.getByTestId('sr-result-row').first()).toBeVisible({ timeout: 180_000 });
  const stateRow = srTab.locator('[data-testid="sr-result-row"][data-anchor^="tss"]:has([data-testid="sr-select"]:enabled)').first();
  await stateRow.getByTestId('sr-select').click();
  await expect.poll(() => kinds(page)).toBe('fp-class,nuc-geometry,state-rule');
  const selected = await selection(page);
  expect(selected.split(',')).toHaveLength(3);
  // The tray shows the three classes.
  const tray = hub.getByTestId('hub-tray');
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('3 classes');
  await shot(page, 'journey_3_three_kinds');

  // 5. Compare › Combinations: one column per selected class; every row a combination with its reads.
  await hub.getByTestId('hub-nav-combos').click();
  const combos = hub.getByTestId('hub-tab-combos');
  await expect(combos.getByTestId('hub-combos-class')).toHaveCount(3, { timeout: 60_000 });
  await expect.poll(() => combos.getByTestId('hub-combo-row').count(), { timeout: 180_000 }).toBeGreaterThan(1);
  const counts = await combos.getByTestId('hub-combo-count').evaluateAll(cells => cells.map(c => Number((c.textContent ?? '0').replace(/,/g, ''))));
  expect(counts.reduce((a, b) => a + b, 0)).toBeGreaterThan(0);
  await shot(page, 'journey_4_combinations');

  // 5b. Compare › Differential: features = the selection (the three kinds); one dataset here, so A against B are two
  //     of the selected classes' read groups. One test per feature: every feature tested, a q in [0, 1].
  await hub.getByTestId('hub-nav-differential').click();
  await expect(hub.getByTestId('hub-diff')).toHaveAttribute('data-features', 'hub-selection');
  await hub.getByTestId('hub-diff-group-classes').click();
  const diff = hub.getByTestId('plots-diff-plot');
  await expect(diff).toHaveAttribute('data-state', 'current', { timeout: 180_000 });
  expect(Number(await diff.getAttribute('data-features'))).toBe(3);
  expect(Number(await diff.getAttribute('data-tested'))).toBeGreaterThan(0);
  await expect(hub.getByTestId('plots-diff-row')).toHaveCount(3);
  await shot(page, 'journey_4b_differential');
  await hub.getByTestId('hub-nav-combos').click();
  await expect(hub.getByTestId('hub-tab-combos')).toBeVisible();

  // 6. The tray's Filter (any of the selected classes): the reads are filtered.
  await tray.getByTestId('hub-tray-more').click();
  await page.getByTestId('hub-tray-menu').locator('[data-action="cs:filter-any"]').click();
  await expect.poll(() => filtered(page), { timeout: 120_000 }).not.toBe('');
  const kept = await filtered(page);
  await shot(page, 'journey_5_filtered');

  // 7. Esc: back on the reads with the same locus, selection and filter.
  await page.keyboard.press('Escape');
  await expect(hub).toHaveCount(0);
  expect(await locus(page)).toBe(where);
  expect(await selection(page)).toBe(selected);
  expect(await filtered(page)).toBe(kept);
  await expect(page.getByTestId('feature-selection-chip')).toBeVisible();

  // 8. H again: the hub on Combinations, the same locus, selection and filter.
  await page.keyboard.press('h');
  await expect(hub).toBeVisible();
  await expect(hub.getByTestId('hub-tab-combos')).toBeVisible();
  await expect(tray.getByTestId('hub-tray-count')).toHaveText('3 classes');
  expect(await locus(page)).toBe(where);
  expect(await selection(page)).toBe(selected);
  expect(await filtered(page)).toBe(kept);
  await page.keyboard.press('Escape');
  await expect(hub).toHaveCount(0);

  expect(refused).toEqual([]);
  expect(errors).toEqual([]);
});
