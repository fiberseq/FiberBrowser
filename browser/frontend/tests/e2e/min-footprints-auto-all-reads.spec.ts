/**
 * Min footprints' automatic relax for uncalled files (3.1.3). It is one value for the whole view, so:
 * - a view of an uncalled file alone (no read has footprint calls: raw evidence for Find classes) relaxes to
 *   "All reads, including uncalled": the reads show, and the notice says "All reads (auto: no footprint calls in
 *   this file)";
 * - a mixed view (a called dataset beside it) keeps the threshold: the uncalled panel shows its card and button, and
 *   the called dataset's hidden reads stay out of its display and analyses.
 *
 * The uncalled file is the tracked NAPA demo's reads at its locus with every call tag removed (MM/ML kept).
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { makeSyntheticData } from './fixtures/syntheticData';
import type { Page } from '@playwright/test';

const REGION = DEMO_FIXTURE.region;
const DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'fb-uncalled-'));
const RAW = path.join(DIR, 'uncalled.bam');
const SCRIPT = `
import sys, pysam
src, out, chrom, start, end = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
CALL_TAGS = ("MA", "Ma", "AQ", "ns", "nl", "nq", "lq", "rq", "as", "al", "aq")
with pysam.AlignmentFile(src) as f, pysam.AlignmentFile(out, "wb", template=f) as o:
    for r in f.fetch(chrom, start, end):
        for t in CALL_TAGS:
            if r.has_tag(t):
                r.set_tag(t, None)
        o.write(r)
pysam.index(out)
`;
const data = makeSyntheticData({ modules: ['pysam'], script: SCRIPT,
  args: [DEMO_FIXTURE.bamPath, RAW, REGION.chrom, String(REGION.start), String(REGION.end)], outputs: [RAW] });

async function open(page: Page, baseUrl: string) {
  await page.setViewportSize({ width: 1500, height: 950 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
  });
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await page.evaluate((r: typeof REGION) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, REGION);
}
const minFootprints = (page: Page) => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().minFootprints as number);
const datasetIds = (page: Page) => page.evaluate(() => ((window as any).__FIBERBROWSER_STORE__.getState().datasets as Array<{ id: string; path?: string }>)
  .map(d => ({ id: d.id, path: d.path ?? '' })));

test.describe('an uncalled file alone', () => {
  test.skip(!data.paths, data.skipReason);
  test.use({ fixtureBam: RAW });

  test('relaxes to All reads and says so', async ({ server, page }) => {
    test.setTimeout(180_000);
    await open(page, server.baseUrl);
    await expect.poll(() => minFootprints(page), { timeout: 60_000 }).toBe(-1);
    const [raw] = await datasetIds(page);
    await expect(page.getByTestId(`min-footprints-notice-${raw.id}`)).toContainText('All reads (auto: no footprint calls in this file)', { timeout: 30_000 });
  });
});

test.describe('a mixed view (a called dataset beside it)', () => {
  test.skip(!data.paths, data.skipReason);
  test.use({ fixtureBam: 'demo' });

  test('keeps the threshold; the uncalled panel offers All reads', async ({ server, page, request }) => {
    test.setTimeout(180_000);
    const add = await request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: RAW, label: 'uncalled' } });
    expect(add.ok()).toBeTruthy();
    await open(page, server.baseUrl);
    const ids = await datasetIds(page);
    expect(ids.length).toBe(2);
    const raw = ids.find(d => d.path.endsWith('uncalled.bam')) ?? ids[1];
    await expect(page.getByTestId(`uncalled-hidden-${raw.id}`)).toBeVisible({ timeout: 60_000 });
    // Settled: the called panel shows its reads, and Min footprints stays at the default.
    await page.waitForTimeout(1500);
    expect(await minFootprints(page)).toBe(5);
    await expect(page.getByTestId(`uncalled-show-all-${raw.id}`)).toBeVisible();
  });
});
