/**
 * Server progress visibility e2e: starts a real FiberBrowser server with the
 * env-gated slow-loader test hook (`FIBERBROWSER_TEST_SLOW_OPS`) and asserts:
 * 1. Startup overlay appears within ~1 s with live server phase & elapsed time
 *    (never flashing "No reads in this view" or the Welcome card);
 * 2. Per-panel progress bar/label and toolbar job list appear within ~1 s with
 *    live server counts/phase and clear cleanly once loading finishes;
 * 3. Clustering server progress appears in panel + toolbar job list and clears;
 * 4. A real Failed-to-fetch network error shows a clear Retry card (not "No
 *    reads in this view") and Retry recovers cleanly.
 */
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect, startServer, stopServer, pickRandomPort } from './fixtures/server';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(__dirname, '../../../..');
const DEMO_BAM = path.join(REPO_ROOT, 'browser', 'data', 'demo', 'napa_ddda.bam');

test('slowed startup, read load, clustering, and fetch-retry show live server progress and clear', async ({ page }) => {
  test.setTimeout(180_000);
  const port = await pickRandomPort();
  const srv = await startServer(null, port, {
    extraArgs: ['--dataset', `${DEMO_BAM}:Demo sample`],
    env: {
      FIBERBROWSER_TEST_SLOW_OPS: 'initial_position:2800,reads_compact:2800,cluster_fit:2600',
    },
  });

  try {
    await page.addInitScript(() => {
      window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
      window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
      localStorage.clear();
    });
    await page.setViewportSize({ width: 1440, height: 900 });

    // 1) Startup overlay appears promptly (< 1.5 s after navigation) with live server phase, never "No reads in this view".
    const navStarted = Date.now();
    await page.goto(`${srv.baseUrl}/`, { waitUntil: 'domcontentloaded' });
    const overlay = page.getByTestId('startup-overlay');
    await expect(overlay).toBeVisible({ timeout: 2_000 });
    const overlayDelayMs = Date.now() - navStarted;
    expect(overlayDelayMs).toBeLessThan(2_000);

    await expect(page.getByTestId('startup-overlay-label')).toContainText(/Opening Demo sample|Checking|Starting/i);
    await expect(page.getByTestId('startup-overlay-elapsed')).toBeVisible();
    await expect(page.getByText('No reads in this view')).toHaveCount(0);
    await expect(page.getByTestId('welcome-card')).toHaveCount(0);

    // Toolbar indicator & hover job list show the server startup work while it runs.
    await expect(page.getByTestId('activity-indicator')).toBeVisible({ timeout: 2_000 });
    await page.getByTestId('activity-indicator').hover();
    await expect(page.getByTestId('activity-list')).toContainText(/Opening Demo sample|Checking/i, { timeout: 2_000 });
    await page.mouse.move(10, 600);

    // 2) Once startup finishes, panels mount and per-panel read progress appears within ~1 s (still no "No reads in this view").
    await expect(overlay).toHaveCount(0, { timeout: 15_000 });
    const panelBusy = page.getByTestId('panel-busy').first();
    await expect(panelBusy).toBeVisible({ timeout: 2_000 });
    await expect(panelBusy).toContainText(/Loading reads/i);
    await expect(page.locator('[data-testid="panel-feedback"] .fb-busy-bar').first()).toBeVisible();
    await expect(page.getByText('No reads in this view')).toHaveCount(0);

    // Hover toolbar dot to verify job list shows the server read load with progress.
    await page.getByTestId('activity-indicator').hover();
    await expect(page.getByTestId('activity-list')).toContainText(/Loading reads/i, { timeout: 2_000 });
    await page.mouse.move(10, 600);

    // Wait for initial reads to finish loading -> all progress indicators clear.
    await page.waitForFunction(
      () => Object.values(window.__FIBERBROWSER_STORE__?.getState().activeReadIds ?? {}).some(ids => ids.length > 0),
      undefined,
      { timeout: 60_000 },
    );
    await expect(page.getByTestId('panel-busy')).toHaveCount(0, { timeout: 15_000 });
    await expect(page.getByTestId('startup-overlay')).toHaveCount(0);
    await expect(page.getByTestId('activity-indicator')).toBeHidden({ timeout: 15_000 });

    // 3) Slowed clustering fit shows phase ("fit ...") in panel + toolbar job list, then clears.
    const { key, dsId } = await page.evaluate(() => {
      const store = window.__FIBERBROWSER_STORE__!;
      const s = store.getState();
      const p = s.panels.find(panel => panel.contentType === 'dataset' && panel.datasetId)!;
      const mid = Math.floor((s.start + s.end) / 2);
      const rule = { ...s.peakRules[0], id: 'test', enabled: true, name: 'test', color: '#167dcd' };
      store.setState({
        clusterPreparationCount: null,
        clusterMethod: 'kmeans',
        clusterK: 3,
        readDisplayMode: 'all',
        allReadsDisplayCap: 150,
        spanningOnly: false,
        minFootprints: 0,
        minFootprintsAuto: false,
        clusterPeakMode: 'accessibility',
        selectedPeaks: new Set([0]),
        peakRules: [rule],
        peaksByRule: { test: [{ start: mid - 250, end: mid + 250, index: 0, layer: 0 }] },
        peaksLocked: true,
      } as never);
      return { key: p.stateKey ?? p.datasetId!, dsId: p.datasetId! };
    });

    // Wait for the read-display setting change above to settle on the server before triggering clustering.
    await expect.poll(
      () => page.evaluate((k: string) => {
        const st = window.__FIBERBROWSER_STORE__?.getState();
        const t = st?.readTrackStatus?.[k];
        return Boolean(t && !t.loading && !t.stale && !t.fetchFailed && t.displayed > 0);
      }, key),
      { timeout: 20_000 },
    ).toBe(true);
    await expect(page.getByTestId('panel-busy')).toHaveCount(0, { timeout: 15_000 });

    await page.getByTestId('cluster-run-button').click();
    const clusterPanelBusy = page.locator(`[data-testid="panel-feedback"][data-panel-key="${key}"] [data-testid="panel-busy"]`);
    await expect(clusterPanelBusy).toBeVisible({ timeout: 2_000 });
    await expect(clusterPanelBusy).toContainText(/Clustering.*fit|Clustering…/i, { timeout: 2_000 });
    await page.getByTestId('activity-indicator').hover();
    await expect(page.getByTestId('activity-list')).toContainText(/Clustering/i, { timeout: 2_000 });
    await page.mouse.move(10, 600);

    await expect(clusterPanelBusy).toHaveCount(0, { timeout: 30_000 });
    await expect(page.getByTestId('activity-indicator')).toBeHidden({ timeout: 15_000 });

    // 4) Real Failed-to-fetch network failure shows a clear Retry card (never "No reads in this view"), and Retry recovers.
    const abortReads = (route: import('@playwright/test').Route) => route.abort('failed');
    await page.route('**/api/reads/compact*', abortReads);
    const retryTarget = await page.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const nextStart = s.start + 50;
      const nextEnd = s.end + 50;
      s.setViewport(s.chrom, nextStart, nextEnd);
      return { chrom: s.chrom, start: nextStart, end: nextEnd };
    });
    const errorCard = page.getByTestId(`read-track-error-card-${dsId}`);
    await expect(errorCard).toBeVisible({ timeout: 15_000 });
    await expect(errorCard).toContainText(/Could not reach the FiberBrowser server|Retry/i);
    await expect(page.getByText('No reads in this view')).toHaveCount(0);

    await page.unroute('**/api/reads/compact*', abortReads);
    const retryResp = page.waitForResponse(
      r => r.url().includes('/api/reads/compact') && r.ok(),
      { timeout: 20_000 },
    );
    await page.getByTestId(`read-track-retry-${dsId}`).click();
    await retryResp;
    await expect(errorCard).toHaveCount(0, { timeout: 20_000 });
    await expect.poll(
      () => page.evaluate(({ k, r }: { k: string; r: { chrom: string; start: number; end: number } }) => {
        const st = window.__FIBERBROWSER_STORE__?.getState();
        const t = st?.readTrackStatus?.[k];
        return Boolean(t && !t.loading && !t.stale && !t.fetchFailed
          && t.chrom === r.chrom && t.start === r.start && t.end === r.end && t.displayed > 0);
      }, { k: key, r: retryTarget }),
      { timeout: 20_000 },
    ).toBe(true);
    await expect(page.getByTestId('panel-busy')).toHaveCount(0, { timeout: 20_000 });
  } finally {
    await stopServer(srv);
  }
});

test('startup auto-jumps to reads after load and defers heartbeat dataset adoption while initial /api/status is in flight', async ({ page }) => {
  test.setTimeout(120_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const port = await pickRandomPort();
  const srv = await startServer(null, port, {
    extraArgs: ['--dataset', `${DEMO_BAM}:Demo sample`],
  });

  try {
    // Track any read fetches sent for the opening default empty viewport (chr2L:1,000,000-1,020,000)
    // before initial_position settles on the demo BAM's covered chr19 region.
    const defaultLocusReadRequests: string[] = [];
    page.on('request', req => {
      const url = req.url();
      if (url.includes('/api/reads/compact')) {
        const sp = new URL(url).searchParams;
        if (sp.get('chrom') === 'chr2L' && sp.get('start') === '1000000' && sp.get('end') === '1020000') {
          defaultLocusReadRequests.push(url);
        }
      }
    });

    // Delay the first initial_position /api/status response long enough for two tab heartbeats to complete.
    let delayedFirstStatus = false;
    let releaseStatus!: () => void;
    const statusGate = new Promise<void>(resolve => { releaseStatus = resolve; });
    let statusInFlight!: () => void;
    const statusSeen = new Promise<void>(resolve => { statusInFlight = resolve; });
    await page.route(/\/api\/status(?:\?|$)/, async route => {
      const url = route.request().url();
      if (!delayedFirstStatus && !url.includes('initial_position=false')) {
        delayedFirstStatus = true;
        statusInFlight();
        await statusGate;
      }
      await route.continue();
    });

    await page.addInitScript(() => {
      (window as unknown as Record<string, unknown>).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
      (window as unknown as Record<string, unknown>).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
      localStorage.clear();
      sessionStorage.clear();
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    });
    await page.setViewportSize({ width: 1600, height: 1000 });
    const hb1 = page.waitForResponse(r => r.url().includes('/api/tabs/heartbeat') && r.request().method() === 'POST', { timeout: 15_000 });
    const navPromise = page.goto(srv.baseUrl);
    await statusSeen;
    await hb1;

    // Wait past the 3 s launch-decision deciding window so ONLY the startup hydration guard suppresses adoption,
    // then trigger visibilitychange to fire heartbeat #2 (steady >= 2) while /api/status is still gated.
    await expect.poll(() => page.evaluate(() => Boolean(window.__FIBERBROWSER_STORE__)), { timeout: 15_000 }).toBe(true);
    await page.waitForTimeout(3_300);
    const hb2 = page.waitForResponse(r => r.url().includes('/api/tabs/heartbeat') && r.request().method() === 'POST', { timeout: 10_000 });
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await hb2;
    await page.waitForTimeout(300);

    // Heartbeat adoption must NOT mount datasets prematurely on the opening default locus while startup hydration is waiting.
    const datasetsDuringHydration = await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().datasets.length);
    expect(datasetsDuringHydration).toBe(0);
    expect(defaultLocusReadRequests).toEqual([]);

    // Release /api/status: page hydrates datasets AND auto-jumps directly to the demo BAM's chr19 reads.
    releaseStatus();
    await navPromise;
    await expect.poll(() => page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().chrom), { timeout: 30_000 }).toBe('chr19');
    await expect.poll(() => page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
    await expect.poll(
      () => page.locator('[data-read-track-render-count]').first().getAttribute('data-read-track-render-count').then(v => Number(v ?? 0)),
      { timeout: 30_000 },
    ).toBeGreaterThan(0);
    expect(defaultLocusReadRequests).toEqual([]);
    expect(errors).toEqual([]);
  } finally {
    await stopServer(srv);
  }
});
