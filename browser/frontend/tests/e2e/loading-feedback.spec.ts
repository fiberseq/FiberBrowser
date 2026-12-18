/**
 * Loading feedback (3.1.5): a slow step shows on its panel (a thin bar and a short label, the content dimmed) and in
 * the toolbar (a dot listing the running jobs), and clears when the step ends. The steps here are held at the network
 * (page.route) so they are slow on purpose: refill after hiding clusters, a clustering run, a read-filter change and
 * navigation. Real backend, the tracked demo BAM.
 */
import { test, expect } from './fixtures/server';
import type { Page, Route } from '@playwright/test';
test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_LOADING_SHOTS;

/** Hold requests matching `pattern` until release() (then they go on to the server). */
async function hold(page: Page, pattern: string) {
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let held = 0;
  const handler = async (route: Route) => { held += 1; await gate; await route.continue().catch(() => {}); };
  await page.route(pattern, handler);
  return {
    held: () => held,
    release: async () => { release(); await page.unroute(pattern, handler); },
  };
}

async function open(page: Page, baseUrl: string, region: { chrom: string; start: number; end: number }) {
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
  });
  await page.setViewportSize({ width: 1600, height: 950 });
  await page.goto(`${baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
  await page.waitForFunction(() => !!window.__FIBERBROWSER_STORE__?.getState().datasets.length);
  await page.evaluate(region => window.__FIBERBROWSER_STORE__!.getState().setViewport(region.chrom, region.start, region.end), region);
  await page.waitForFunction(() => Object.values(window.__FIBERBROWSER_STORE__!.getState().activeReadIds).some(ids => ids.length > 0),
    undefined, { timeout: 90_000 });
  await expect(page.getByTestId('panel-busy')).toHaveCount(0, { timeout: 30_000 });
  return page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const p = s.panels.find(p => p.contentType === 'dataset' && p.datasetId)!;
    return p.stateKey ?? p.datasetId!;
  });
}

async function prepareCluster(page: Page, region: { chrom: string; start: number; end: number }, k: number) {
  await page.evaluate(({ region, k }) => {
    const store = window.__FIBERBROWSER_STORE__!;
    const midpoint = Math.floor((region.start + region.end) / 2);
    const rule = { ...store.getState().peakRules[0], id: 'test', enabled: true, name: 'test', color: '#167dcd' };
    store.setState({ clusterPreparationCount: null, clusterMethod: 'kmeans', clusterK: k,
      readDisplayMode: 'all', allReadsDisplayCap: 150, spanningOnly: false, minFootprints: 0, minFootprintsAuto: false,
      clusterPeakMode: 'accessibility', selectedPeaks: new Set([0]),
      peakRules: [rule], peaksByRule: { test: [{ start: midpoint - 300, end: midpoint + 300, index: 0, layer: 0 }] }, peaksLocked: true } as any);
  }, { region, k });
}

const panelBusy = (page: Page, key: string) => page.locator(`[data-testid="panel-feedback"][data-panel-key="${key}"] [data-testid="panel-busy"]`);

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.screenshot({ path: `${SHOTS}/${name}.png` });
}

test('clustering, then hiding all but one cluster: each step shows on the panel and in the toolbar, then clears', async ({ page, server }) => {
  test.setTimeout(180_000);
  const region = server.defaultRegion!;
  const key = await open(page, server.baseUrl, region);
  await prepareCluster(page, region, 3);

  // Clustering held at the server: the panel says so, the toolbar names it, and its dot lists it.
  const nav = page.getByTestId('top-nav');
  const clusterAll = await hold(page, '**/api/cluster_all?*');
  await page.getByTestId('cluster-run-button').click();
  await expect.poll(clusterAll.held, { timeout: 30_000 }).toBeGreaterThan(0);
  await expect(panelBusy(page, key)).toHaveText('Clustering…');
  await expect(page.locator('[data-testid="panel-feedback"] .fb-busy-bar').first()).toBeVisible();
  await expect(page.locator('[data-panel-body][data-busy="1"]').first()).toBeVisible();
  await expect(page.getByTestId('nav-status')).toHaveText('Clustering...');
  // The dot takes no room in the toolbar's row: the toolbar does not wrap, and the dot is inside it, over no control.
  await expect(page.getByTestId('activity-indicator')).toBeVisible();
  // The toolbar is as tall with the dot as with the dot taken out of the page.
  const withDot = (await nav.boundingBox())!.height;
  const withoutDot = await page.evaluate(() => {
    const dot = document.querySelector('[data-testid="activity-indicator"]') as HTMLElement;
    const bar = document.querySelector('[data-testid="top-nav"]') as HTMLElement;
    const display = dot.style.display;
    dot.style.display = 'none';
    const h = bar.getBoundingClientRect().height;
    dot.style.display = display;
    return h;
  });
  expect(withDot).toBe(withoutDot);
  const placement = await page.evaluate(() => {
    const dot = document.querySelector('[data-testid="activity-indicator"]')!.getBoundingClientRect();
    const bar = document.querySelector('[data-testid="top-nav"]')!.getBoundingClientRect();
    const overlaps = [...document.querySelectorAll('[data-testid="top-nav"] button, [data-testid="top-nav"] input, [data-testid="top-nav"] select')]
      .map(el => el.getBoundingClientRect())
      .filter(r => r.width > 0 && r.left < dot.right && dot.left < r.right && r.top < dot.bottom && dot.top < r.bottom).length;
    return { inside: dot.left >= bar.left && dot.right <= bar.right + 0.5 && dot.top >= bar.top && dot.bottom <= bar.bottom + 0.5, overlaps };
  });
  expect(placement).toEqual({ inside: true, overlaps: 0 });
  await page.getByTestId('activity-indicator').hover();
  await expect(page.getByTestId('activity-list')).toContainText('Clustering…');
  // The list is above the floating status label (the label does not paint over it).
  expect(await page.evaluate(() => {
    const list = document.querySelector('[data-testid="activity-list"]')!.getBoundingClientRect();
    const hit = document.elementFromPoint(list.right - 4, list.top + 8);
    return !!hit?.closest('[data-testid="activity-list"]');
  })).toBe(true);
  await shot(page, 'clustering');
  await page.mouse.move(10, 600);
  await clusterAll.release();
  await page.waitForFunction(key => Object.keys(window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[key] ?? {}).length > 0, key,
    { timeout: 60_000 });
  await expect(panelBusy(page, key)).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByTestId('nav-status')).toHaveCount(0, { timeout: 30_000 });

  // Hide all but one cluster with refill held: "Filling from all reads…" on the panel and beside the toggle.
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().openAnalysisPanel('cluster-detail'));
  const refill = await hold(page, '**/api/assign_to_clusters?*');
  const first = await page.evaluate(key => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const ids = [...new Set(Object.values(s.clusterAssignments[key]))].filter(c => c >= 0).sort((a, b) => a - b);
    return ids[0];
  }, key);
  await page.evaluate(({ key, first }) => window.__FIBERBROWSER_STORE__!.getState().setClusterFocus(key, new Set([first])), { key, first });
  await expect.poll(refill.held, { timeout: 30_000 }).toBeGreaterThan(0);
  await expect(panelBusy(page, key)).toHaveText('Filling from all reads…');
  await expect(page.getByTestId('cluster-refill-busy')).toContainText('Filling from all reads…');
  await page.getByTestId('activity-indicator').hover();
  await expect(page.getByTestId('activity-list')).toContainText('Filling from all reads…');
  await shot(page, 'refill');
  await page.mouse.move(10, 600);
  await refill.release();
  await expect(panelBusy(page, key)).toHaveCount(0, { timeout: 60_000 });
  await expect(page.getByTestId('cluster-refill-busy')).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByTestId('activity-indicator')).toBeHidden({ timeout: 30_000 });
  await expect(page.getByTestId('cluster-refill-status')).toBeVisible();
});

test('a read-filter change and a navigation show on the panel while the reads load, then clear', async ({ page, server }) => {
  test.setTimeout(150_000);
  const region = server.defaultRegion!;
  const key = await open(page, server.baseUrl, region);

  // Max gap: the same view's reads reload under the new filter.
  let reads = await hold(page, '**/api/reads/compact*');
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().setTerminalGapThreshold(300));
  await expect.poll(reads.held, { timeout: 30_000 }).toBeGreaterThan(0);
  await expect(panelBusy(page, key)).toHaveText('Updating reads…');
  await expect(page.locator('[data-panel-body][data-busy="1"]').first()).toBeVisible();
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible();   // stale reads stay drawn
  await shot(page, 'read-filter');
  await reads.release();
  await expect(panelBusy(page, key)).toHaveCount(0, { timeout: 60_000 });
  await expect(page.locator('[data-panel-body][data-busy="1"]')).toHaveCount(0);

  // Navigation: a new view's reads.
  reads = await hold(page, '**/api/reads/compact*');
  const shift = Math.floor((region.end - region.start) / 2);
  await page.evaluate(({ r, shift }) => window.__FIBERBROWSER_STORE__!.getState().setViewport(r.chrom, r.start + shift, r.end + shift), { r: region, shift });
  await expect.poll(reads.held, { timeout: 30_000 }).toBeGreaterThan(0);
  await expect(panelBusy(page, key)).toHaveText(/Loading reads…|Updating reads…/);
  await expect(page.getByTestId('activity-indicator')).toBeVisible();
  await shot(page, 'navigation');
  await reads.release();
  await expect(panelBusy(page, key)).toHaveCount(0, { timeout: 60_000 });
  await expect(page.getByTestId('activity-indicator')).toBeHidden({ timeout: 30_000 });
});
