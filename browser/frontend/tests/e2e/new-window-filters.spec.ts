/**
 * A page that opens on a workspace whose read settings are already set adopts them (3.1.5): a second window
 * (File > New Window in the app, Cmd+N; the sidebar's New Window; Open in Web Browser) or a reload must not change
 * the reads another window shows. Before, a page sent its own default filters on load (FIRE aq >= 230 replaced the
 * first window's zq >= 200 on the server while that window still showed zq >= 200). A session file that carries its
 * own filters still applies them. Real backend, the tracked demo BAM.
 */
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const FILTER = { layer: 'nuc', quality_name: 'zq', min_value: 200 };
const OTHER = { layer: 'nuc', quality_name: 'zq', min_value: 150 };

const serverFilters = (page: Page) => page.evaluate(async () => {
  const body = await (await fetch('/api/quality_filters')).json();
  return (body.filters ?? []).map((f: any) => ({ layer: f.layer, quality_name: f.quality_name, min_value: f.min_value }));
});

const storeFilters = (page: Page) => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().activeColormap.qualityFilters
  .filter((f: any) => f.enabled && f.minValue > 0)
  .map((f: any) => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue })));

const setFilters = (page: Page, f: typeof FILTER) => page.evaluate(v => (window as any).__FIBERBROWSER_STORE__.getState()
  .setQualityFilters([{ layer: v.layer, qualityName: v.quality_name, minValue: v.min_value, enabled: true }]), f);

/** The reads and nucleosome calls the server builds for the region (what the windows draw and analyse). */
const counts = (page: Page) => page.evaluate(async (r: typeof REGION) => {
  const datasets = (await (await fetch('/api/datasets')).json()).datasets;
  const id = encodeURIComponent(datasets[0].id);
  const body = await (await fetch(`/api/reads/compact?chrom=${r.chrom}&start=${r.start}&end=${r.end}&dataset_id=${id}`
    + '&include_layers=true&layer_names=nuc,tf,msp')).json();
  const reads = body.reads ?? [];
  return { reads: reads.length, nuc: reads.reduce((n: number, x: any) => n + (x.layers?.nuc?.intervals?.length ?? 0), 0) };
}, REGION);

async function open(page: Page, url: string) {
  await page.goto(url);
  await page.waitForLoadState('networkidle');
  await page.evaluate((r: typeof REGION) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, REGION);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 90_000 });
}

test('a second window and a reload keep the workspace read filters; a session file still applies its own', async ({ server, page }, testInfo) => {
  test.setTimeout(300_000);
  await page.context().addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    if (!sessionStorage.getItem('__e2e_cleared')) {
      localStorage.clear();
      sessionStorage.setItem('__e2e_cleared', '1');
    }
  });
  await open(page, server.baseUrl);
  // A session saved with the page's default filters (for the last step).
  const defaults = await serverFilters(page);
  await page.getByTestId('settings-rail-toggle').click();
  await page.getByTestId('settings-tab-file').click();
  const savedDefaults = page.waitForEvent('download');
  await page.getByTestId('settings-sidebar').getByRole('button', { name: 'Save session' }).click();
  const defaultsFile = testInfo.outputPath('defaults-session.json');
  await (await savedDefaults).saveAs(defaultsFile);

  // Window A filters its reads.
  await setFilters(page, FILTER);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([FILTER]);
  const before = await counts(page);
  expect(before.reads).toBeGreaterThan(0);

  // Window B opens on the same server, sharing the app's storage (one browser context).
  const second = await page.context().newPage();
  await open(second, server.baseUrl);
  await expect.poll(() => storeFilters(second), { timeout: 30_000 }).toEqual([FILTER]);  // B shows the same filters
  await second.waitForTimeout(2_000);  // anything B would still send has landed
  expect(await serverFilters(page)).toEqual([FILTER]);
  expect(await storeFilters(page)).toEqual([FILTER]);
  expect(await counts(page)).toEqual(before);

  // Window A changes its filter after B opened: B shows it, on its poll (no focus) and on focus.
  await setFilters(page, OTHER);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([OTHER]);
  await expect.poll(() => storeFilters(second), { timeout: 20_000 }).toEqual([OTHER]);
  expect(await serverFilters(second)).toEqual([OTHER]);  // B didn't send anything back
  await setFilters(page, FILTER);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([FILTER]);
  await second.bringToFront();
  await expect.poll(() => storeFilters(second), { timeout: 20_000 }).toEqual([FILTER]);
  await page.bringToFront();
  expect(await counts(page)).toEqual(before);

  // A reload of window A keeps them too.
  await open(page, server.baseUrl);
  await expect.poll(() => storeFilters(page), { timeout: 30_000 }).toEqual([FILTER]);
  await page.waitForTimeout(2_000);
  expect(await serverFilters(page)).toEqual([FILTER]);
  expect(await counts(page)).toEqual(before);

  // A session saved with zq >= 200, opened in a new page after the workspace moved to zq >= 150, applies its own
  // filters: the page first joins (zq >= 150), then the session's are an explicit change and are sent.
  await page.getByTestId('settings-rail-toggle').click();
  await page.getByTestId('settings-tab-file').click();
  const download = page.waitForEvent('download');
  await page.getByTestId('settings-sidebar').getByRole('button', { name: 'Save session' }).click();
  const file = testInfo.outputPath('session.json');
  await (await download).saveAs(file);
  await setFilters(page, OTHER);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([OTHER]);
  const third = await page.context().newPage();
  await open(third, server.baseUrl);
  await expect.poll(() => storeFilters(third), { timeout: 30_000 }).toEqual([OTHER]);
  await third.getByTestId('settings-rail-toggle').click();
  await third.getByTestId('settings-tab-file').click();
  const imported = third.waitForResponse(r => r.url().includes('/api/session/import') && r.request().method() === 'POST');
  await third.getByTestId('restore-session-file-input').setInputFiles(file);
  expect((await (await imported).json()).success).toBe(true);
  await expect.poll(() => storeFilters(third), { timeout: 60_000 }).toEqual([FILTER]);
  await expect.poll(() => serverFilters(third), { timeout: 60_000 }).toEqual([FILTER]);

  // A session whose filters equal the page's defaults, applied while a new page is still joining the workspace
  // (its join held), is explicit: the server ends on the session's filters, not the workspace's (Codex r4 #4).
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  const fourth = await page.context().newPage();
  await fourth.route('**/api/read_settings/join', async route => { await held; await route.continue(); });
  await fourth.goto(server.baseUrl);
  await fourth.getByTestId('settings-rail-toggle').click();
  await fourth.getByTestId('settings-tab-file').click();
  const restored = fourth.waitForResponse(r => r.url().includes('/api/session/import') && r.request().method() === 'POST');
  await fourth.getByTestId('restore-session-file-input').setInputFiles(defaultsFile);
  expect((await (await restored).json()).success).toBe(true);
  release();
  await expect.poll(() => serverFilters(fourth), { timeout: 60_000 }).toEqual(defaults);
  await expect.poll(() => storeFilters(fourth), { timeout: 60_000 }).toEqual(defaults);
});
