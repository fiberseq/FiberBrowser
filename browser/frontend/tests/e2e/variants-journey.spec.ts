/**
 * The 3.2.1 Variants journey (V8), clicked through as a user does: find → inspect (the lens, the evidence, the graph)
 * → genotype split → compare → the hub's Combinations → save, reload and restore the session.
 *
 * - The synthetic SNP + SV BAM (tests/make_snp_sv_demo_bam.py: a 1.5 kb deletion, a 400 bp insertion and two SNPs)
 *   and a second aligned dataset (a ~60% subset with renamed reads, "Sample B"), at 1440 and 1280: Find pools both;
 *   a row click opens Inspect › Reads (the lens) and Evidence (the Difference inspector, docked); Graph without a
 *   package says why; ticking the insertion and a SNP makes the selection; Genotype › Split into panels… opens the
 *   ticked groups; Compare › docks the carriers vs non-carriers card; Show in Hub › Combinations has a column per
 *   selected variant; the saved session restores the tab, the focus, the policy and the selection.
 * - The HG002 slice through the e2e environment (the aligned BAM, the live-lift BAM and manifest, the graph helper and
 *   the HPRC package; skipped without them): the heterozygous insertion is one Find row seen as SV, lift difference and
 *   graph bubble; a click shows Reads + Graph; Split by carrier from the graph's Carriers submenu runs the one
 *   genotype action; Compare docks the graph card; the session restores Inspect with the focus.
 *
 * Runs with the hub on and with FIBERBROWSER_E2E_HUB_FLAG=0 (the hub's docked panel then).
 */
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { hubFlagOn, openHubSection, openVariantsAt, variantsClassicOn } from './fixtures/panelActions';
import { pickRandomPort, startServer, stopServer, type ServerProcess } from './fixtures/server';

const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const PYTHON = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python';
const VIEW = { chrom: 'chrSV', start: 8_000, end: 16_000 };

const COPY_SCRIPT = `
import sys, zlib, pysam
src, out = sys.argv[1], sys.argv[2]
with pysam.AlignmentFile(src) as bam, pysam.AlignmentFile(out, 'wb', template=bam) as dst:
    for r in bam.fetch(until_eof=True):
        if zlib.crc32(r.query_name.encode()) % 10 >= 6:
            continue
        r.query_name = 'b_' + r.query_name
        dst.write(r)
pysam.index(out)
`;

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;
const variantsState = (page: Page) => store(page, s => s.panels.find((p: any) => p.contentType === 'variants')?.variants ?? null);

async function prepare(page: Page, width: number) {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.removeItem('fiberbrowser_variants_classic');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  return errors;
}

async function readsSettled(page: Page, datasets: number) {
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 60_000 }).toBe(datasets);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 60_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 120_000 }).toBe(0);
}

/** Save the session as the toolbar's Save does (a download), and return the file. */
async function saveSession(page: Page, file: string): Promise<any> {
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  await (await download).saveAs(file);
  return JSON.parse(readFileSync(file, 'utf8'));
}

/** Open a saved session as the toolbar's Open does (the file picker answered with the file; no native dialog). */
async function restoreSession(page: Page, file: string) {
  await page.unroute('**/api/pick_file**');
  await page.route('**/api/pick_file**', route => route.fulfill({ json: { success: true, path: file, paths: [file] } }));
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
    page.getByTestId('load-file-button').click(),
  ]);
  expect((await response.json()).success).toBe(true);
  await expect(page.getByTestId('load-file-button')).toBeEnabled();
  await page.unroute('**/api/pick_file**');
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
}

test.describe('on the synthetic SNP + SV BAM and a second dataset', () => {
  let BAM = '';
  test.use({
    fixtureBam: async ({}, use) => {
      const dir = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v8-journey-'));
      BAM = path.join(dir, 'snp_sv_demo.bam');
      execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'make_snp_sv_demo_bam.py'), BAM], { stdio: 'inherit' });
      await use(BAM);
    },
  });

  function subsetBam(): string {
    const out = path.join(path.dirname(BAM), 'sample_b.bam');
    if (existsSync(`${out}.bai`)) return out;
    const run = spawnSync(PYTHON, ['-c', COPY_SCRIPT, BAM, out], { encoding: 'utf-8' });
    if (run.status !== 0 || !existsSync(`${out}.bai`)) throw new Error(`could not write the second BAM: ${(run.stderr || run.error?.message || '').trim()}`);
    return out;
  }

  for (const width of [1440, 1280]) {
    test(`find → inspect → genotype split → compare → hub Combinations → session restore (${width} px)`, async ({ page, server }, info) => {
      test.setTimeout(600_000);
      const errors = await prepare(page, width);
      const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: subsetBam(), label: 'Sample B' } })).json();
      expect(added.success, JSON.stringify(added)).toBe(true);
      await page.goto(`${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`);
      await readsSettled(page, 2);
      const [first, second] = await store(page, s => s.datasets.map((d: any) => d.id as string));
      const hub = await hubFlagOn(page);

      // 1. Find: both datasets pooled, a column each; the SNP scan (Scan SNPs) and the SVs in one table.
      const panel = await openVariantsAt(page, { tab: 'find' });
      expect(await variantsClassicOn(page)).toBe(false);
      await expect(page.getByTestId('variants-scope')).toContainText('Pooled:');
      await expect.poll(() => page.getByTestId('variants-find-column').evaluateAll(els => els.map(e => (e as HTMLElement).dataset.dataset)), { timeout: 60_000 })
        .toEqual([first, second]);
      // The synthetic reads are ~19 deep at the SNPs: Filters ▸ Depth ≥ 10 (the default, 20, would hide them).
      await page.getByTestId('variants-filters-fold-toggle').click();
      await page.getByTestId('variants-min-depth').fill('10');
      await page.getByTestId('variants-min-depth').press('Tab');
      await page.getByTestId('variants-filters-fold-toggle').click();
      await page.getByTestId('variants-scan').click();
      const snpRows = page.getByTestId('variants-row');
      await expect(snpRows.first()).toBeVisible({ timeout: 120_000 });
      const ins = page.locator('[data-testid="variants-sv"][data-sv^="I:"]');
      const del = page.locator('[data-testid="variants-sv"][data-sv^="D:"]');
      await expect(ins).toHaveCount(1, { timeout: 60_000 });
      await expect(del).toHaveCount(1);
      await expect(ins.getByTestId('variants-find-seen')).toHaveText(['SV']);
      for (const ds of [first, second]) await expect(ins.locator(`[data-testid="variants-find-cell"][data-dataset="${ds}"]`)).toContainText('n=', { timeout: 60_000 });

      // 2. Inspect: a click on the insertion's row is the focus, at Inspect › Reads (the lens); the selection is untouched.
      const lens = page.waitForResponse(r => r.url().includes('/api/insertions/lens') && r.ok());
      await ins.getByTestId('variants-sv-name').click();
      await lens;
      await expect(panel.getByTestId('variants-panel').or(page.getByTestId('variants-panel')).first()).toHaveAttribute('data-inspect-view', 'reads');
      await expect(page.getByTestId('variants-card')).toHaveAttribute('data-kind', 'ins');
      await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 60_000 });
      await expect(page.getByTestId('variants-card-carrier-counts').first()).toContainText('confirmed', { timeout: 60_000 });
      expect(await store(page, s => s.selectedFeatures.length)).toBe(0);
      const focus = (await variantsState(page))?.focus;
      expect(focus).toMatchObject({ kind: 'sv', datasetId: first });
      //    Evidence: the Difference inspector docked in Variants (nothing floats over the reads) and the SNP linkage.
      await page.getByTestId('variants-inspect-view-evidence').click();
      await expect(page.getByTestId('variants-inspect-evidence').getByTestId('difference-inspector')).toBeVisible({ timeout: 60_000 });
      await expect(page.getByTestId('difference-inspector')).toHaveAttribute('data-docked', 'true');
      await expect(page.getByRole('dialog', { name: 'Inspect difference' })).toHaveCount(0);
      await expect(page.getByTestId('variants-sv-linkage')).toBeVisible();
      //    Graph: no package covers chrSV, and the view says so (Register a graph package…).
      await page.getByTestId('variants-inspect-view-graph').click();
      await expect(page.getByTestId('variants-inspect-graph-empty-title')).toHaveText(/No graph package covers this locus|The graph helper is not available/, { timeout: 60_000 });

      // 3. Genotype: tick the insertion and a SNP (the one selection), then Genotype › from the footer.
      await openVariantsAt(page, { tab: 'find' });
      await ins.getByTestId('variants-sv-select').check();
      await snpRows.first().getByTestId('variants-find-select').check();
      await expect(page.getByTestId('variants-selected')).toHaveText('2 selected');
      await page.getByTestId('variants-to-genotype').click();
      await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'genotype');
      const chips = page.getByTestId('variants-genotype-chips');
      await expect(chips).toHaveAttribute('data-svs', '1');
      await expect(chips).toHaveAttribute('data-snps', '1');
      const groups = page.locator('[data-testid="variants-combo"][data-kind="combo"]');
      await expect.poll(() => groups.count(), { timeout: 120_000 }).toBeGreaterThanOrEqual(2);
      await expect(page.getByTestId('variants-genotype-dataset')).toHaveCount(2);
      //    Split into panels…: the ticked groups, one panel each (the same dialog as 3.2.0).
      const ticks = page.getByTestId('variants-genotype-tick');
      for (let i = 0; i < Math.min(2, await ticks.count()); i++) if (!(await ticks.nth(i).isChecked())) await ticks.nth(i).check();
      for (let i = 2; i < await ticks.count(); i++) if (await ticks.nth(i).isChecked()) await ticks.nth(i).uncheck();
      await page.getByTestId('variants-combos-split').click();
      await expect(page.getByTestId('variant-split-dialog')).toBeVisible({ timeout: 30_000 });
      await page.getByTestId('variant-split-open').click();
      await expect.poll(() => store(page, s => s.panels.filter((p: any) => p.readSubset).length), { timeout: 60_000 }).toBeGreaterThanOrEqual(2);
      await page.getByTestId('split-panel-close-all').first().click();
      await expect.poll(() => store(page, s => s.panels.filter((p: any) => p.readSubset).length), { timeout: 30_000 }).toBe(0);

      // 4. Compare: the insertion's carriers vs non-carriers in both datasets (Find's row menu › Compare ›), docked.
      await openVariantsAt(page, { tab: 'find' });
      const quant = page.waitForResponse(r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST');
      await ins.getByTestId('variants-find-row-menu').click();
      await page.getByTestId('variants-find-compare').click();
      expect((await quant).ok()).toBe(true);
      await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'compare');
      const card = page.getByTestId('variant-quant-card');
      await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 180_000 });
      await expect(card).toHaveAttribute('data-docked', 'true');
      await expect(page.getByTestId('variant-quant-counts')).toContainText('carriers');
      expect(Number(await page.getByTestId('quant-result').getAttribute('data-groups'))).toBe(4);

      // 5. The hub: Show in Hub (the footer), then Combinations: a column per selected variant, rows with reads.
      await openVariantsAt(page, { tab: 'find' });
      // (Closing a split by an SV takes it out of the selection, as 3.2.0 did: tick the insertion again.)
      if (!(await ins.getByTestId('variants-sv-select').isChecked())) await ins.getByTestId('variants-sv-select').check();
      await expect(page.getByTestId('variants-selected')).toHaveText('2 selected');
      await page.getByTestId('variants-to-hub').click();
      if (hub) await expect(page.getByTestId('hub-workspace')).toBeVisible({ timeout: 30_000 });
      else await expect.poll(() => store(page, s => s.panels.some((p: any) => p.contentType === 'feature-hub'))).toBe(true);
      await openHubSection(page, 'combos');
      const combos = page.getByTestId('hub-tab-combos').first();
      await expect(combos.getByTestId('hub-combos-class')).toHaveCount(2, { timeout: 120_000 });
      await expect.poll(() => combos.getByTestId('hub-combo-row').count(), { timeout: 180_000 }).toBeGreaterThan(1);
      const counts = await combos.getByTestId('hub-combo-count').evaluateAll(cells => cells.map(c => Number((c.textContent ?? '0').replace(/,/g, ''))));
      expect(counts.reduce((a, b) => a + b, 0)).toBeGreaterThan(0);
      if (hub) { await page.keyboard.press('Escape'); await expect(page.getByTestId('hub-workspace')).toHaveCount(0); }

      // 6. Save, reload, restore: Variants comes back at Inspect with the same focus, policy and selection.
      await openVariantsAt(page, { tab: 'inspect' });
      await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'inspect');
      const before = await variantsState(page);
      const selectedBefore = await store(page, s => s.selectedFeatures.map((f: any) => `${f.kind}|${f.id}|${f.datasetId ?? ''}`).sort());
      const file = info.outputPath('variants-journey-session.json');
      const saved = await saveSession(page, file);
      const savedPanel = (saved.frontend?.panels ?? []).find((p: any) => p.contentType === 'variants');
      expect(savedPanel?.variants?.tab).toBe('inspect');
      expect(savedPanel?.variants?.focus?.id).toBe(focus.id);
      await page.reload();
      await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
      writeFileSync(file, JSON.stringify(saved));
      await restoreSession(page, file);
      await expect.poll(async () => (await variantsState(page))?.tab, { timeout: 60_000 }).toBe('inspect');
      const after = await variantsState(page);
      expect(after?.focus?.id).toBe(before?.focus?.id);
      expect(after?.policy ?? null).toEqual(before?.policy ?? null);
      await expect.poll(() => store(page, s => s.selectedFeatures.map((f: any) => `${f.kind}|${f.id}|${f.datasetId ?? ''}`).sort())).toEqual(selectedBefore);
      await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'inspect');
      await expect(page.getByTestId('variants-card')).toHaveAttribute('data-kind', 'ins', { timeout: 60_000 });
      expect(errors).toEqual([]);
    });
  }
});

// ── The HG002 slice: aligned + lifted + graph ───────────────────────────────────────────────────────────────────────
const HELPER = process.env.FIBERBROWSER_TEST_GRAPH_HELPER?.trim() ?? '';
const HPRC = process.env.FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE?.trim() ?? '';
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const NATIVE = process.env.FIBERBROWSER_TEST_LIFT_NATIVE ?? '';
const GRAPH_READY = [HELPER, HPRC, LIFT_BAM, LIFT_MAP, NATIVE].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0'
  && Boolean(process.env.FIBERBROWSER_TEST_FASTA);
const WINDOW = [128_630_000, 128_680_000] as const;

async function graphServer(): Promise<ServerProcess> {
  const scratch = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v8-graph-'));
  const env = { FIBERBROWSER_GRAPH_HELPER: HELPER, FIBERBROWSER_GRAPH_PACKAGES: HPRC, FIBERBROWSER_GRAPH_REGISTRY: path.join(scratch, 'reg.json') };
  const saved: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(env)) { saved[k] = process.env[k]; process.env[k] = v; }
  try { return await startServer(null, await pickRandomPort()); } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

test('HG002 aligned + lifted + graph: one Find row, Reads + Graph, split by carrier, the graph card in Compare, session restore', async ({ page }, info) => {
  test.skip(!GRAPH_READY, 'needs the graph helper, the HPRC package, the live-lift demo data and FIBERBROWSER_TEST_FASTA');
  test.setTimeout(1_200_000);
  const server = await graphServer();
  try {
    const errors = await prepare(page, 1440);
    await page.goto(`${server.baseUrl}/?chr=chr3&start=128650000&end=128660000`);
    await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__?.getState().chroms.length ?? 0), { timeout: 120_000 }).toBeGreaterThan(0);
    // The aligned dataset (a neutral label), then the lifted one through Open › Add live lift (a graph host).
    const nat = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: NATIVE, label: 'Sample A · aligned' } })).json();
    expect(nat.success, JSON.stringify(nat).slice(0, 300)).toBe(true);
    await page.evaluate(d => (window as any).__FIBERBROWSER_STORE__.getState().addDataset(d), nat.dataset);
    await page.getByTestId('open-menu-button').click();
    await page.getByTestId('open-menu-add-live-lift').click();
    await page.getByTestId('live-lift-bams').fill(LIFT_BAM);
    await page.getByTestId('live-lift-manifest').fill(LIFT_MAP);
    await expect(page.getByTestId('live-lift-haplotypes')).toContainText('MAT');
    await page.getByTestId('live-lift-dialog').getByLabel('Name (optional)').fill('Sample A · lifted');
    await page.getByTestId('live-lift-add').click();
    await expect.poll(() => store(page, s => s.panels.filter((p: any) => p.viewMode === 'graph').length), { timeout: 120_000 }).toBe(1);
    await expect.poll(() => store(page, s => s.datasets.some((x: any) => x.live_lift && x.live_lift.key)), { timeout: 120_000 }).toBe(true);
    await page.evaluate(() => { const st = (window as any).__FIBERBROWSER_STORE__;
      st.setState({ datasets: st.getState().datasets.map((d: any) => (d.live_lift ? { ...d, label: 'Sample A · lifted' } : d)) }); });
    const hostId = await store(page, s => s.panels.find((p: any) => p.viewMode === 'graph').id as string);
    const reg = (await (await page.request.get(`${server.baseUrl}/api/graph/registrations`)).json()).registrations[0];
    const feats = (await (await page.request.post(`${server.baseUrl}/api/graph/features`, { data: { registration_id: reg.id, revisions: reg.revisions,
      target: 'grch38_chr3', start: WINDOW[0], end: WINDOW[1], min_bp: 300 } })).json()).features as Array<{ id: string; zygosity: string; bp: number; position: number }>;
    const het = feats.find(f => f.zygosity === 'heterozygous')!;
    expect(het).toBeTruthy();
    await page.evaluate(([a, b]) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport('chr3', a, b), [het.position - 1500, het.position + 1500] as const);
    const graph = page.locator(`[data-testid="graph-host-body"][data-panel-id="${hostId}"] [data-testid="graph-panel"]`);
    await expect.poll(async () => Number(await graph.getAttribute('data-graph-reads') || 0), { timeout: 180_000 }).toBeGreaterThan(20);

    // 1. Find: the insertion is one row, seen as an SV (aligned), a lift difference and a graph bubble.
    await openVariantsAt(page, { tab: 'find' });
    await page.locator('[data-variants-kind="insertions"]').click();
    const row = page.locator('[data-find-row]').filter({ has: page.locator('[data-testid="variants-find-seen"][data-seen="graph"]') })
      .filter({ has: page.locator('[data-testid="variants-find-seen"][data-seen="sv"]') }).first();
    await expect(row).toBeVisible({ timeout: 300_000 });

    // 2. Inspect: a click → Reads (the lens on the aligned reads); Reads + Graph shows the paths beside it.
    await row.locator('[data-testid="variants-sv-name"], [data-testid="variants-find-name"]').first().click();
    const panel = page.getByTestId('variants-panel');
    await expect(panel).toHaveAttribute('data-tab', 'inspect');
    await expect(page.getByTestId('variants-card-seen-as').filter({ hasText: 'GRAPH' })).toHaveCount(1, { timeout: 120_000 });
    await page.getByTestId('variants-inspect-view-reads+graph').click();
    await expect(page.getByTestId('variants-inspect-reads-graph').locator('[data-testid="variants-graph-path"][data-status="carried"]').first()).toBeVisible({ timeout: 180_000 });
    await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 180_000 });
    const focusId = (await variantsState(page))?.focus?.id;
    expect(focusId).toBeTruthy();

    // 3. Genotype: the graph's Carriers › Split by carrier runs the one genotype action (peer panels per haplotype).
    const hit = async () => page.evaluate(([pid, p]) => {
      const e = (window as any).__FIBERBROWSER_GRAPH_SCENES__?.[pid as string];
      const h = e?.scene?.hits.filter((x: any) => (x.payload.kind === 'slot' || x.payload.kind === 'allele')
        && [p, (p as number) - 1].includes(x.payload.group?.target?.start) && x.x1 - x.x0 > 2).at(-1);
      return h ? { x: (h.x0 + h.x1) / 2 + e.offset, y: (h.y0 + h.y1) / 2 } : null;
    }, [hostId, het.position] as const);
    const clickGraph = async () => {
      await expect.poll(hit, { timeout: 60_000 }).not.toBeNull();
      const canvas = graph.getByTestId('graph-panel-canvas');
      const at = (await hit())!;
      const box = (await canvas.boundingBox())!;
      const css = await canvas.evaluate((c: HTMLCanvasElement) => c.clientWidth);
      await page.mouse.click(box.x + at.x * (box.width / css), box.y + at.y * (box.width / css), { button: 'right' });
    };
    await clickGraph();
    const menu = page.getByTestId('graph-panel-menu');
    await menu.getByText('Carriers', { exact: true }).click();
    await menu.getByText(/^Split (into panels )?by carrier/).first().click();
    await expect.poll(() => store(page, s => s.panels.filter((p: any) => p.readSubset && /insertion/.test(p.readSubset.label)).length), { timeout: 180_000 })
      .toBeGreaterThanOrEqual(2);
    await openVariantsAt(page, { tab: 'genotype' });
    await expect(page.getByTestId('variants-notice')).toContainText('Graph carriers › split');
    // Split × closes a split set (the graph split makes one per lifted haplotype and the aligned dataset): close each.
    await expect.poll(async () => {
      const close = page.getByTestId('split-panel-close-all').first();
      if (await close.count()) await close.click().catch(() => {});
      return store(page, s => s.panels.filter((p: any) => p.readSubset).length);
    }, { timeout: 60_000, intervals: [1000] }).toBe(0);

    // 4. Compare: Quantify this insertion… docks the graph card in Variants › Compare.
    await clickGraph();
    await page.getByTestId('graph-panel-menu').getByText(/^Quantify this insertion/).click();
    await expect(panel).toHaveAttribute('data-tab', 'compare');
    const graphCard = page.getByTestId('variants-compare').getByTestId('graph-quant-card');
    await expect(graphCard).toBeVisible({ timeout: 120_000 });
    await expect(graphCard).toHaveAttribute('data-docked', 'true');
    await expect(graphCard).toHaveAttribute('data-state', 'ready', { timeout: 300_000 });

    // 5. Save and restore: Variants at Compare with the graph card's insertion.
    const file = info.outputPath('variants-journey-hg002.json');
    const saved = await saveSession(page, file);
    expect((saved.frontend?.panels ?? []).find((p: any) => p.contentType === 'variants')?.variants?.tab).toBe('compare');
    await openVariantsAt(page, { tab: 'find' });
    await restoreSession(page, file);
    await expect.poll(async () => (await variantsState(page))?.tab, { timeout: 120_000 }).toBe('compare');
    await expect(page.getByTestId('variants-compare').getByTestId('graph-quant-card')).toBeVisible({ timeout: 300_000 });
    expect(errors).toEqual([]);
  } finally {
    await stopServer(server);
  }
});
