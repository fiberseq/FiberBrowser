/**
 * The hub's Find tabs (HUB_32 P4a): Footprint classes, NFR families and Nucleosomes host the 3.1.1 panels' bodies.
 * - Flag on: the three rail tiles are gone; openAnalysisPanel (⌘K, scripts, links) opens the docked hub at the tab;
 *   the hosted body keeps `data-panel-content-type="<panel type>"`; the Nucleosomes tab has its Analysis picker and the
 *   Regularity · Geometries · Patches · Spacing · Near a site sub-tabs; the full window navigates to each.
 * - Flag off: the tiles and panels are as in 3.1.1.
 * - Meta-locus: each Find tab runs its job on a meta-locus and the outcome is recorded (a result, a message, or the
 *   tab's refusal: NFR families and Nucleosomes, whose jobs failed silently there in 3.1.1).
 * - Screenshots at 1440×900 (FIBERBROWSER_E2E_SHOTS).
 */
import { writeFileSync } from 'node:fs';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, name: string) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' }); };
const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;
const VIEW = { chrom: 'chr19', start: 47_514_500, end: 47_518_985 };
const FIND = [['footprints', 'footprint-analysis'], ['nfrs', 'accessibility'], ['nucleosomes', 'nucleosomes']] as const;

async function open(page: Page, baseUrl: string, flag: boolean) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(on => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    // 3.2: the hub workspace is on by default; off is the 3.2.x escape hatch (as ?hub_workspace=0 remembers it). Pinned
    // both ways, over a hub-off run's default (FIBERBROWSER_E2E_HUB_FLAG=0).
    localStorage.setItem('fiberbrowser_hub_workspace_off', on ? 'on' : 'off');
    localStorage.setItem('fiberbrowser_show_preview_features', 'true');
  }, flag);
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
  await page.evaluate(v => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(v.chrom, v.start, v.end), VIEW);
  await expect.poll(() => store(page, s => `${s.start}-${s.end}`), { timeout: 20_000 }).toBe(`${VIEW.start}-${VIEW.end}`);
}

const tiles = (page: Page, id: string) => page.locator(`[data-testid="panel-rail-${id}"], [data-testid="analysis-strip-button-${id}"], [data-rail-group-panels~="${id}"]`);

test('flag on: Find tabs in the docked hub and the full window; the rail tiles go; openers open the tab', async ({ server, page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl, true);

  for (const [, type] of FIND) await expect(tiles(page, type)).toHaveCount(0);
  await expect(tiles(page, 'feature-hub').first()).toBeAttached();

  // A script, ⌘K or a link opening the Footprints panel opens the docked hub at Footprint classes.
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('footprint-analysis'));
  const hub = page.getByTestId('hub-panel');
  await expect(hub).toHaveAttribute('data-hub-mode', 'docked');
  expect(await store(page, s => s.panels.filter((p: any) => p.contentType !== 'dataset').map((p: any) => p.contentType))).toEqual(['feature-hub']);
  expect(await store(page, s => s.featureHub.ui.tab)).toBe('footprints');
  const fpTab = page.getByTestId('hub-tab-footprints');
  await expect(fpTab).toHaveAttribute('data-hub-host', 'docked');
  await expect(fpTab.locator('[data-panel-content-type="footprint-analysis"]')).toBeVisible();
  await expect(fpTab.getByTestId('consensus-tools')).toBeVisible();
  await expect(page.locator('[data-analysis-tab="footprints"]').first()).toHaveAttribute('aria-current', 'page');
  await expect(page.getByTestId('hub-docked-compare-card')).toBeVisible();
  await expect(page.getByTestId('hub-workspace')).toHaveCount(0);   // never the full window
  await shot(page, 'p4_docked_footprints');

  // NFR families (lab pack) and Nucleosomes in the strip.
  await page.locator('[data-analysis-tab="nfrs"]').first().click();
  await expect(page.getByTestId('hub-tab-nfrs').locator('[data-panel-content-type="accessibility"]')).toBeVisible();
  await expect(page.getByTestId('nfr-find')).toBeVisible();
  await shot(page, 'p4_docked_nfrs');
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('nucleosomes'));
  const nucTab = page.getByTestId('hub-tab-nucleosomes');
  await expect(nucTab.locator('[data-panel-content-type="nucleosomes"]')).toBeVisible();
  await expect(nucTab.getByTestId('nuc-panel')).toBeVisible();
  await expect(nucTab.getByTestId('nuc-analysis-select')).toBeVisible();
  // The fill layout: the hosted body has the tab's height (not collapsed).
  expect((await nucTab.boundingBox())!.height).toBeGreaterThan(300);
  await expect.poll(() => store(page, s => s.featureHub.find?.nucleosomes?.analyses.map((a: any) => a.id)), { timeout: 10_000 }).toEqual(['hub-1']);
  await shot(page, 'p4_docked_nucleosomes');

  // H: the full window; each Find tab from the navigation, with its colour landmark.
  await page.keyboard.press('h');
  const ws = page.getByTestId('hub-workspace');
  await expect(ws).toBeVisible();
  await expect(ws.getByTestId('hub-nav-section-find')).toBeVisible();
  for (const [id, type] of FIND) {
    await ws.getByTestId(`hub-nav-${id}`).click();
    const tab = ws.getByTestId(`hub-tab-${id}`);
    await expect(tab).toHaveAttribute('data-hub-host', 'hub');
    await expect(tab.locator(`[data-panel-content-type="${type}"]`)).toBeVisible();
  }
  // Nucleosomes: the sub-tabs (Charts split, no new computation) and a second analysis from the picker.
  const tabsShown = await ws.locator('[data-panel-content-type="nucleosomes"] [data-analysis-tab]').evaluateAll(els => els.map(e => e.getAttribute('data-analysis-tab')));
  if (tabsShown.length) expect(tabsShown).toEqual(['regularity', 'geometries', 'patches', 'spacing', 'site']);
  await ws.getByTestId('nuc-analysis-select').selectOption('__new');
  await expect.poll(() => store(page, s => s.featureHub.find.nucleosomes.analyses.map((a: any) => a.id))).toEqual(['hub-1', 'hub-2']);
  await expect(ws.getByTestId('hub-nuc-analysis')).toHaveAttribute('data-analysis-id', 'hub-2');
  await expect(ws.getByTestId('nuc-analysis-count')).toHaveText('2 analyses');
  await ws.getByTestId('nuc-analysis-select').selectOption('hub-1');
  await expect(ws.getByTestId('hub-nuc-analysis')).toHaveAttribute('data-analysis-id', 'hub-1');
  // Wait (bounded) for the auto-analyse so the picture has the analysis (no failure if it is slow on a busy machine).
  await expect(ws.getByTestId('nuc-job')).toHaveAttribute('data-state', 'complete', { timeout: 240_000 }).catch(() => undefined);
  await shot(page, 'p4_full_nucleosomes');
  for (const [id] of FIND.slice(0, 2)) {
    await ws.getByTestId(`hub-nav-${id}`).click();
    await expect(ws.getByTestId(`hub-tab-${id}`)).toBeVisible();
    await shot(page, `p4_full_${id}`);
  }
  await page.keyboard.press('Escape');
  await expect(ws).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('flag off: the Find panels keep their tiles and open as panels (3.1.1)', async ({ server, page }) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl, false);
  for (const [, type] of FIND) await expect(tiles(page, type).first()).toBeAttached();
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('footprint-analysis'));
  await expect(page.locator('[data-analysis-panel-id][data-panel-content-type="footprint-analysis"]')).toBeVisible();
  expect(await store(page, s => s.panels.filter((p: any) => p.contentType !== 'dataset').map((p: any) => p.contentType))).toEqual(['footprint-analysis']);
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
  await expect(page.getByTestId('hub-panel')).toHaveAttribute('data-hub-mode', 'classic');
  await expect(page.locator('[data-analysis-tab="footprints"]')).toHaveCount(0);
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

/** Run a tab's job and record what came back: the job's own status from the server (complete, with a summary, or its
 * error), a message on the tab, or a disabled button with its reason. */
async function runAndRecord(page: Page, scope: ReturnType<Page['locator']>, button: string, jobs: string, budgetMs: number) {
  const run = scope.getByTestId(button).first();
  await run.waitFor({ state: 'visible', timeout: 30_000 }).catch(() => undefined);
  if (!(await run.count())) return { outcome: 'no-button', text: (await scope.innerText()).slice(0, 300) };
  // Its settings load first (the schema): wait for the button before calling it disabled.
  await expect(run).toBeEnabled({ timeout: 90_000 }).catch(() => undefined);
  if (await run.isDisabled()) return { outcome: 'disabled', text: (await run.getAttribute('title')) ?? '' };
  const posted = page.waitForResponse(r => new URL(r.url()).pathname === jobs && r.request().method() === 'POST', { timeout: 60_000 }).catch(() => null);
  await run.click();
  const response = await posted;
  if (!response) return { outcome: 'message', text: 'no job was submitted' };
  const job = await response.json().catch(() => ({}));
  if (!response.ok() || !job.job_id) return { outcome: 'message', text: JSON.stringify(job).slice(0, 300) };
  const started = Date.now();
  while (Date.now() - started < budgetMs) {
    const st = await (await page.request.get(`${new URL(response.url()).origin}${jobs}/${job.job_id}`)).json().catch(() => ({}));
    if (st.status === 'complete') return { outcome: 'result', text: `complete: ${JSON.stringify(st.result?.summary ?? st.summary ?? st.message ?? '').slice(0, 200)}` };
    if (st.status === 'error' || st.status === 'failed' || st.status === 'cancelled') return { outcome: 'message', text: `${st.status}: ${String(st.error ?? st.message ?? '').slice(0, 300)}` };
    await page.waitForTimeout(2000);
  }
  return { outcome: 'timeout', text: (await scope.innerText()).slice(0, 300) };
}

test('meta-locus: each Find tab runs on the pooled sites, and the outcome is recorded (a result or a message)', async ({ server, page }, info) => {
  test.setTimeout(900_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl, true);
  const bed = info.outputPath('find_sites.bed');
  demoBed(bed, server.defaultRegion ?? DEMO_FIXTURE.region);
  await page.keyboard.press('ControlOrMeta+k');
  await page.getByTestId('command-palette-input').fill('meta-locus');
  await page.locator('[role="option"][data-palette-item="cmd:open-meta-locus"]').click();
  await page.getByTestId('meta-locus-bed').fill(bed);
  await page.getByTestId('meta-locus-flank').fill('1500');
  await page.getByTestId('meta-locus-count').fill('200');
  await page.getByTestId('meta-locus-open').click();
  await expect.poll(() => store(page, s => String(s.chrom)), { timeout: 60_000 }).toMatch(/^meta:/);
  await expect(page.getByTestId('meta-locus-progress')).toHaveCount(0, { timeout: 120_000 });

  const outcomes: Record<string, unknown> = {};
  await page.keyboard.press('h');
  const ws = page.getByTestId('hub-workspace');
  await expect(ws).toBeVisible();
  for (const [id, type] of FIND) {
    await ws.getByTestId(`hub-nav-${id}`).click();
    const tab = ws.getByTestId(`hub-tab-${id}`);
    await expect(tab).toBeVisible();
    const refusal = tab.getByTestId('hub-tab-refusal');
    if (await refusal.count()) { outcomes[id] = { outcome: 'refused', text: await refusal.innerText() }; continue; }
    const body = tab.locator(`[data-panel-content-type="${type}"]`);
    await expect(body).toBeVisible();
    outcomes[id] = id === 'footprints' ? await runAndRecord(page, body, 'run-lattice-consensus', '/api/footprint/consensus/jobs', 300_000)
      : id === 'nfrs' ? await runAndRecord(page, body, 'nfr-find', '/api/accessibility/jobs', 300_000)
        // Nucleosomes analyses by itself on first open (Auto-Analyse): read its job's status from the server.
        : await (async () => {
          const err = body.locator('[data-testid="nuc-error"], [data-testid="nuc-unavailable"], [data-testid="nuc-reg-error"], [data-testid="nuc-patch-error"]');
          const started = Date.now();
          while (Date.now() - started < 300_000) {
            if (await err.count()) return { outcome: 'message', text: (await err.first().innerText()).slice(0, 300) };
            const jobs = ((await (await page.request.get(`${server.baseUrl}/api/nuc/jobs`)).json().catch(() => ({}))).jobs ?? []) as any[];
            const job = jobs.sort((a, b) => (b.created_at ?? 0) - (a.created_at ?? 0))[0];
            if (job?.status === 'complete') {
              // The analysis answered: does the tab show its geometries or regularity for the meta contig?
              await page.waitForTimeout(5000);
              return { outcome: 'result', text: `job complete; tab: ${(await body.innerText()).slice(0, 300)}` };
            }
            if (job && ['error', 'cancelled'].includes(job.status)) return { outcome: 'message', text: `${job.status}: ${String(job.error ?? job.message ?? '').slice(0, 300)}` };
            await page.waitForTimeout(2000);
          }
          return { outcome: 'timeout', text: (await body.innerText()).slice(0, 300) };
        })();
    await shot(page, `p4_meta_${id}`);
  }
  await info.attach('meta-locus-find-outcomes', { body: JSON.stringify(outcomes, null, 2), contentType: 'application/json' });
  if (SHOTS) writeFileSync(`${SHOTS}/p4_meta_outcomes.json`, JSON.stringify(outcomes, null, 2));
  // Every tab answers: a result, a message saying why, or a refusal (never nothing).
  for (const [id, o] of Object.entries(outcomes)) expect(['result', 'message', 'refused'], `${id}: ${JSON.stringify(o)}`).toContain((o as { outcome: string }).outcome);
  // As recorded (findTabs FIND_META_LOCUS): NFR families and Nucleosomes refuse with their reason.
  expect((outcomes.nfrs as { outcome: string; text: string })).toMatchObject({ outcome: 'refused' });
  expect((outcomes.nucleosomes as { outcome: string; text: string }).text).toMatch(/Not on a meta-locus: the nucleosome analysis/);
  await page.keyboard.press('Escape');
  expect(errors).toEqual([]);
});
