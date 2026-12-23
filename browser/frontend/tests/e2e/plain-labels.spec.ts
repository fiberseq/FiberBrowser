/**
 * Plain labels (LABELS_PLAIN.md): Find classes shows its few Basic options under the stringency slider and every
 * other FiberHMM consensus control under Advanced, in plain words, with whichever FiberHMM is installed (3.3.1
 * ships the wording; older releases get FiberBrowser's copy, services/parameter_labels.json).
 *
 * Screenshots (1440×900) when FIBERBROWSER_E2E_SHOTS is set: find_classes_basic.png, find_classes_advanced.png.
 */
import type { Page } from '@playwright/test';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { openHubTab } from './fixtures/panelActions';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, locator: ReturnType<Page['getByTestId']>, name: string) => {
  if (!SHOTS) return;
  await page.waitForTimeout(300);
  await locator.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' });
};

test('Find classes: plain labels, Basic options visible, the rest under Advanced', async ({ page, server }) => {
  test.setTimeout(120_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  const { chrom, start, end } = DEMO_FIXTURE.region;
  await page.getByTestId('location-search-input').fill(`${chrom}:${start}-${end}`);
  await page.getByTestId('location-search-submit').click();

  await openHubTab(page, 'footprint-analysis');
  const panel = page.getByTestId('consensus-tools');
  await expect(panel).toBeVisible();
  await expect(panel.getByTestId('family-engine-name')).toContainText('Class finder');

  // Basic: the CpG control (the demo is DddA) and CPU cores, next to the stringency slider; nothing else. FiberHMM 3.3
  // has the CpG mask choice (input.use_m5c); before 3.3 its on/off switch (input.ddda_m5c_correction) stands in.
  const schema = await (await page.request.get(`${server.baseUrl}/api/footprint/consensus/schema`)).json();
  const hasMaskChoice = schema.groups.input.some((c: { name: string }) => c.name === 'use_m5c');
  const basic = panel.getByTestId('consensus-basic-options');
  await expect(basic).toBeVisible();
  if (hasMaskChoice) {
    await expect(basic.getByTestId('consensus-param-input-use_m5c')).toContainText('CpG mask (DddA)');
    await expect(basic.getByTestId('consensus-param-input-use_m5c').locator('option')).toHaveText(['Automatic (from the BAM)', 'On', 'Off']);
  } else {
    await expect(basic.getByTestId('consensus-param-input-ddda_m5c_correction')).toContainText('Allow CpG masking (DddA)');
  }
  await expect(basic.getByTestId('consensus-param-compute-cores')).toContainText('CPU cores');
  await expect(basic.locator('[data-testid^="consensus-param-"]')).toHaveCount(2);
  await shot(page, panel, 'find_classes_basic');

  // Advanced: every group open, under plain names; the old implementation names are gone.
  await panel.evaluate(el => el.querySelectorAll('details').forEach(d => { (d as HTMLDetailsElement).open = true; }));
  await expect(panel.getByTestId('consensus-param-input-correct_native')).toContainText('Re-call footprints first');
  await expect(panel.getByTestId('consensus-param-input-native_minimum_opportunities')).toContainText('Minimum readable sites per call');
  await expect(panel.getByTestId('consensus-param-recaller-stringency')).toContainText('Class stringency');
  await expect(panel.locator('summary', { hasText: 'Reads and footprint calls' })).toHaveCount(1);
  await expect(panel.locator('summary', { hasText: 'Class search and read scoring' })).toHaveCount(1);
  for (const old of ['Replay corrected native TF decoder', 'Native decoder minimum opportunities', '(as fiberhmm-call', 'Native input',
    'Lattice recaller: discovery']) await expect(panel).not.toContainText(old);
  // Basic controls are not repeated under Advanced.
  await expect(panel.getByTestId(hasMaskChoice ? 'consensus-param-input-use_m5c' : 'consensus-param-input-ddda_m5c_correction')).toHaveCount(1);
  // The advanced settings in the window (the source-path disclosure stays closed: no local paths in a screenshot).
  if (SHOTS) {
    await panel.evaluate(el => el.querySelectorAll('details').forEach(d => {
      if (/FiberHMM source|Caller source/.test(d.querySelector('summary')?.textContent ?? '')) (d as HTMLDetailsElement).open = false; }));
    const first = panel.locator('summary', { hasText: /Reads and footprint calls|Native input/ }).first();
    await first.evaluate(el => el.scrollIntoView({ block: 'start' }));
    await page.waitForTimeout(300);
    await page.screenshot({ path: `${SHOTS}/find_classes_advanced.png`, animations: 'disabled' });
  }
  expect(errors).toEqual([]);
});
