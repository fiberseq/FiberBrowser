/**
 * Variants › Inspect (3.2.1, V4): the docked inspectors and the views of one variant.
 *
 * On the synthetic insertion BAM (tests/insertion_fixtures.py, always run):
 * - the SV row's insertion opens Inspect › Reads with the variant card (kind, size, locus, carriers with tiers from
 *   /api/variants/carriers); ⌘-click on it opens Inspect › Evidence with the Difference inspector docked (nothing
 *   floats over the reads) and the SNP linkage; Graph without a package is the plain empty state with Register a graph
 *   package…; Sequence names its inputs; with previews off Graph is hidden and a line says why.
 * On the synthetic SNP BAM (tests/make_snp_demo_bam.py): a SNP's Inspect (allele counts by strand, DAF status).
 * With the graph helper, the HPRC package and the live-lift demo data (skipped without them): the graph's Inspect on
 * the heterozygous insertion opens Inspect › Graph (the graph inspector docked, the paths with a carriage table), Reads
 * + Graph on the aligned dataset's insertion, Graph › Identify this allele → Sequence, and Evidence on the lifted
 * dataset (the assembly inspection docked).
 *
 * FIBERBROWSER_VARIANTS_SHOTS: a folder for the screenshots (else the test's output folder).
 */
import type { Page } from '@playwright/test';
import { test, expect } from './fixtures/server';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync } from 'node:fs';
import os, { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { pickRandomPort, startServer, stopServer, type ServerProcess } from './fixtures/server';

const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const PYTHON = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python';
const SHOTS = process.env.FIBERBROWSER_VARIANTS_SHOTS?.trim();
const shot = async (page: Page, name: string) => {
  await page.screenshot({ path: SHOTS ? path.join(SHOTS, name) : test.info().outputPath(name) });
};

async function prepare(page: Page, width = 1440, height = 900) {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width, height });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    if (!window.sessionStorage.getItem('fb-e2e-kept')) { window.localStorage.clear(); window.sessionStorage.setItem('fb-e2e-kept', '1'); }
    window.sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  return errors;
}

const variantsState = (page: Page) => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().panels.find((p: any) => p.contentType === 'variants')?.variants ?? null);

/** Put the Variants panel at a place with a focus (as a Find row or a hub hit does), through the page's store. */
async function setVariants(page: Page, patch: Record<string, unknown>, extra: Record<string, unknown> = {}) {
  await page.evaluate(([p, x]) => {
    const s = (window as any).__FIBERBROWSER_STORE__;
    if (!s.getState().panels.some((q: any) => q.contentType === 'variants')) s.getState().openAnalysisPanel('variants');
    s.setState({ panels: s.getState().panels.map((q: any) => (q.contentType === 'variants' ? { ...q, ...(x as object), variants: { ...(q.variants ?? {}), ...(p as object) } } : q)) });
  }, [patch, extra] as const);
}

async function togglePreviews(page: Page) {
  await page.keyboard.press('ControlOrMeta+k');
  const palette = page.getByTestId('command-palette');
  await expect(palette).toBeVisible();
  await page.getByTestId('command-palette-input').fill('preview features');
  const toggle = palette.locator('[role="option"][data-palette-item="toggle:view.preview-features"]');
  await expect(toggle).toBeVisible();
  await toggle.click();
  await page.keyboard.press('Escape');
}

test.describe('on the synthetic insertion BAM', () => {
  const VIEW = { chrom: 'chrT', start: 11_000, end: 19_000 };
  test.use({
    fixtureBam: async ({}, use) => {
      const dir = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-inspect-'));
      execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'insertion_fixtures.py'), dir], { stdio: 'inherit' });
      await use(path.join(dir, 'insertion.bam'));
    },
  });

  for (const width of [1440, 1280]) {
    test(`Inspect an insertion at ${width}: card, Evidence docked, Graph empty state, Sequence inputs, previews off`, async ({ page, server }) => {
      test.setTimeout(180_000);
      const errors = await prepare(page, width);
      const firstReads = page.waitForResponse(r => r.url().includes('/api/reads/compact') && r.url().includes('chrT') && r.ok());
      await page.goto(`${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`);
      const payload = await (await firstReads).json();
      const data = payload.datasets ? Object.values(payload.datasets)[0] as any : payload;
      const ins = data.sv_summary.clusters.find((c: any) => c.t === 'I' && c.len > 1500);
      expect(ins).toBeTruthy();
      const reads = page.locator('canvas[data-copilot-track="reads"]');
      await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
      const svTrack = page.locator('canvas[data-testid^="sv-track-canvas-"]');
      await expect(svTrack).toHaveCount(1, { timeout: 15_000 });
      const at = async (pos: number) => {
        const box = (await svTrack.boundingBox())!;
        const sidebar = Number(await reads.getAttribute('data-track-sidebar')) || 0;
        return { x: box.x + sidebar + ((pos - VIEW.start) / (VIEW.end - VIEW.start)) * (box.width - sidebar), y: box.y + box.height / 2 };
      };

      // The SV row's insertion › Open this insertion in the lens: Inspect › Reads, with the variant card.
      let p = await at(ins.ref);
      await page.mouse.click(p.x, p.y, { button: 'right' });
      await page.getByTestId('track-context-menu').getByRole('menuitem', { name: 'Open this insertion in the lens' }).click();
      const panel = page.getByTestId('variants-panel');
      await expect(panel).toHaveAttribute('data-inspect-view', 'reads');
      const card = page.getByTestId('variants-card');
      await expect(card).toHaveAttribute('data-kind', 'ins');
      await expect(card.getByTestId('variants-card-title')).toContainText(/Insertion \+\d/);
      await expect(card.getByTestId('variants-card-seen-as').first()).toHaveAttribute('data-source', 'sv');
      await expect(card.getByTestId('variants-card-carrier-counts').first()).toContainText('confirmed', { timeout: 60_000 });
      await expect(card.getByTestId('variants-card-copy')).toBeVisible();
      await expect(page.getByTestId('insertion-lens')).toBeVisible();

      // ⌘-click the SV row's insertion: Inspect › Evidence, the Difference inspector docked in Variants (one body).
      p = await at(ins.ref);
      await page.keyboard.down('ControlOrMeta');
      await page.mouse.click(p.x, p.y);
      await page.keyboard.up('ControlOrMeta');
      await expect(panel).toHaveAttribute('data-inspect-view', 'evidence');
      const inspector = page.getByTestId('difference-inspector');
      await expect(inspector).toHaveCount(1);
      await expect(inspector).toHaveAttribute('data-docked', 'true');
      await expect(page.getByTestId('variants-inspect-evidence').getByTestId('difference-inspector')).toBeVisible();
      await expect(page.getByRole('dialog', { name: 'Inspect difference' })).toHaveCount(0);
      await expect(page.getByTestId('variants-sv-linkage')).toBeVisible();
      // The SNP linkage loads (no SNP here: the result says so, or the request says why).
      await page.getByTestId('variants-sv-linkage').click();
      await expect(page.getByTestId('variants-sv-linkage-result').or(page.getByTestId('variants-evidence-linkage').getByRole('status')).first()).toBeVisible({ timeout: 60_000 });
      expect((await variantsState(page))?.focus).toMatchObject({ kind: 'sv', id: `I:${ins.ref}:${ins.len}` });
      if (width === 1440) await shot(page, 'v4-evidence-native.png');

      // Graph with no package: the plain empty state, Register a graph package… (a typed path, no file dialog).
      await page.getByTestId('variants-inspect-view-graph').click();
      await expect(page.getByTestId('variants-inspect-graph-empty-title')).toHaveText(/No graph package covers this locus|The graph helper is not available|Looking for this variant/, { timeout: 30_000 });
      await expect(page.getByTestId('variants-inspect-graph-empty-title')).not.toHaveText(/Looking/, { timeout: 30_000 });
      if (await page.getByTestId('variants-graph-register').count()) {
        await page.getByTestId('variants-graph-register').click();
        await expect(page.getByTestId('variants-graph-register-path')).toBeVisible();
        // A typed path that is no package: registered nothing, and says why (never a file dialog).
        await page.getByTestId('variants-graph-register-path').fill(path.join(tmpdir(), 'not-a-graph-package'));
        await page.getByTestId('variants-graph-register-submit').click();
        await expect(page.getByTestId('variants-graph-register-message')).toContainText(/Not registered|Registered/, { timeout: 30_000 });
      }
      if (width === 1440) await shot(page, 'v4-graph-no-package.png');

      // Sequence: Identify, its inputs named.
      await page.getByTestId('variants-inspect-view-sequence').click();
      await expect(page.getByTestId('variants-sequence-input')).toContainText('graph allele');

      // Previews off: Graph is hidden and a line says why.
      await togglePreviews(page);
      await expect(page.getByTestId('variants-inspect-previews-off')).toContainText('Previews off');
      await expect(page.getByTestId('variants-inspect-view-graph')).toHaveCount(0);
      await page.getByTestId('variants-inspect-view-reads').click();
      if (width === 1440) await shot(page, 'v4-previews-off.png');
      await togglePreviews(page);
      await expect(page.getByTestId('variants-inspect-view-graph')).toBeVisible();
      expect(errors).toEqual([]);
    });
  }
});

test.describe('on the synthetic SNP BAM', () => {
  const VIEW = { chrom: 'chrSNP', start: 7_000, end: 11_000 };
  test.use({
    fixtureBam: async ({}, use) => {
      const bam = path.join(mkdtempSync(path.join(tmpdir(), 'fiberbrowser-snp-inspect-')), 'snp_demo.bam');
      execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'make_snp_demo_bam.py'), bam], { stdio: 'inherit' });
      await use(bam);
    },
  });

  test('Inspect a SNP: allele counts by strand, DAF status, linked SVs on request', async ({ page, server }) => {
    test.setTimeout(120_000);
    const errors = await prepare(page);
    await page.goto(`${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`);
    await expect(page.locator('canvas[data-copilot-track="reads"]')).toHaveCount(1, { timeout: 30_000 });
    const scan = page.waitForResponse(r => r.url().endsWith('/api/variants/snps') && r.request().method() === 'POST');
    await setVariants(page, { tab: 'find', findKind: 'snps' });
    const snps = (await (await scan).json()).snps as Array<{ id: string; pos: number }>;
    expect(snps.length).toBeGreaterThan(0);
    const dataset = await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().datasets[0].id);
    await setVariants(page, { tab: 'inspect', inspect: { view: 'reads' }, focus: { kind: 'var-snp', source: `browser:snp:${dataset}`, id: snps[0].id,
      datasetId: dataset, chrom: VIEW.chrom, start: snps[0].pos, end: snps[0].pos + 1 } });
    const focus = page.getByTestId('variants-snp-focus');
    await expect(focus).toHaveAttribute('data-snp', snps[0].id);
    await expect(focus.getByTestId('variants-snp-counts')).toContainText('+');
    await expect(focus.getByTestId('variants-snp-daf')).toBeVisible();
    await focus.getByTestId('variants-snp-find-linked').click();
    await expect(focus.getByTestId('variants-snp-linked')).toContainText(/No SV in view is linked|its carriers carry/, { timeout: 60_000 });
    await shot(page, 'v4-snp-focus.png');
    expect(errors).toEqual([]);
  });
});

// ── With the graph helper, the HPRC package and the live-lift demo data ─────────────────────────────────────────────
const HELPER = process.env.FIBERBROWSER_TEST_GRAPH_HELPER?.trim() ?? '';
const HPRC = process.env.FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE?.trim() ?? '';
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const NATIVE = process.env.FIBERBROWSER_TEST_LIFT_NATIVE ?? '';
const READY = [HELPER, HPRC, LIFT_BAM, LIFT_MAP].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0'
  && Boolean(process.env.FIBERBROWSER_TEST_FASTA);
const WINDOW = [128_630_000, 128_680_000] as const;

async function graphServer(): Promise<ServerProcess> {
  const scratch = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-variants-inspect-'));
  const env = { FIBERBROWSER_GRAPH_HELPER: HELPER, FIBERBROWSER_GRAPH_PACKAGES: HPRC, FIBERBROWSER_GRAPH_REGISTRY: path.join(scratch, 'reg.json') };
  const saved: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(env)) { saved[k] = process.env[k]; process.env[k] = v; }
  try { return await startServer(null, await pickRandomPort()); } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

test('the heterozygous graph insertion (HPRC): Inspect › Graph docked, Reads + Graph, Identify this allele, Evidence on the lifted dataset', async ({ page }) => {
  test.skip(!READY, 'needs the graph helper, the HPRC package, the live-lift demo data and FIBERBROWSER_TEST_FASTA');
  test.setTimeout(900_000);
  const server = await graphServer();
  try {
    const errors = await prepare(page);
    await page.goto(`${server.baseUrl}/?chr=chr3&start=128650000&end=128660000`);
    await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__?.getState().chroms.length ?? 0), { timeout: 120_000 }).toBeGreaterThan(0);
    const haveNative = Boolean(NATIVE && existsSync(NATIVE));
    let nativeId = '';
    let nativeDataset: Record<string, unknown> | null = null;
    if (haveNative) {
      const r = await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: NATIVE, label: 'sample_A (GRCh38)' } });
      expect(r.ok()).toBe(true);
      nativeDataset = (await r.json()).dataset ?? null;
      nativeId = nativeDataset?.id ?? '';
    }
    await page.getByTestId('open-menu-button').click();
    await page.getByTestId('open-menu-add-live-lift').click();
    await page.getByTestId('live-lift-bams').fill(LIFT_BAM);
    await page.getByTestId('live-lift-manifest').fill(LIFT_MAP);
    await expect(page.getByTestId('live-lift-haplotypes')).toContainText('MAT');
    await page.getByTestId('live-lift-add').click();
    const get = <T,>(fn: string) => page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn) as Promise<T>;
    await expect.poll(() => get<number>('s => s.panels.filter(p => p.viewMode === "graph").length'), { timeout: 120_000 }).toBe(1);
    const hostId = await get<string>('s => s.panels.find(p => p.viewMode === "graph").id');
    await expect.poll(() => get<boolean>('s => s.datasets.some(x => x.live_lift && x.live_lift.key)'), { timeout: 120_000 }).toBe(true);
    // Neutral labels for the screenshots (as the mocks: Sample A · lifted / aligned).
    await page.evaluate(() => { const st = (window as any).__FIBERBROWSER_STORE__;
      st.setState({ datasets: st.getState().datasets.map((d: any) => (d.live_lift ? { ...d, label: 'Sample A · lifted' } : d)) }); });
    const lifted = await get<{ id: string; key: string }>('s => { const d = s.datasets.find(x => x.live_lift && x.live_lift.key); return { id: d.id, key: d.live_lift.key }; }');

    const reg = (await (await page.request.get(`${server.baseUrl}/api/graph/registrations`)).json()).registrations[0];
    const feats = (await (await page.request.post(`${server.baseUrl}/api/graph/features`, { data: { registration_id: reg.id, revisions: reg.revisions,
      target: 'grch38_chr3', start: WINDOW[0], end: WINDOW[1], min_bp: 300 } })).json()).features as Array<{ id: string; zygosity: string; bp: number; position: number }>;
    const het = feats.find(f => f.zygosity === 'heterozygous')!;
    expect(het).toBeTruthy();
    await page.evaluate(([a, b]) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport('chr3', a, b), [het.position - 1500, het.position + 1500] as const);
    const graph = page.locator(`[data-testid="graph-host-body"][data-panel-id="${hostId}"] [data-testid="graph-panel"]`);
    await expect.poll(async () => Number(await graph.getAttribute('data-graph-start') || 0), { timeout: 120_000 }).toBe(het.position - 1500);
    await expect.poll(async () => Number(await graph.getAttribute('data-graph-reads') || 0), { timeout: 120_000 }).toBeGreaterThan(20);
    const hit = async () => page.evaluate(([pid, p]) => {
      const e = (window as any).__FIBERBROWSER_GRAPH_SCENES__?.[pid as string];
      const h = e?.scene?.hits.filter((x: any) => (x.payload.kind === 'slot' || x.payload.kind === 'allele')
        && [p, (p as number) - 1].includes(x.payload.group?.target?.start) && x.x1 - x.x0 > 2).at(-1);
      return h ? { x: (h.x0 + h.x1) / 2 + e.offset, y: (h.y0 + h.y1) / 2 } : null;
    }, [hostId, het.position] as const);
    await expect.poll(hit, { timeout: 60_000 }).not.toBeNull();
    const canvas = graph.getByTestId('graph-panel-canvas');
    const at = (await hit())!;
    const box = (await canvas.boundingBox())!;
    const css = await canvas.evaluate((c: HTMLCanvasElement) => c.clientWidth);
    await page.mouse.click(box.x + at.x * (box.width / css), box.y + at.y * (box.width / css), { button: 'right' });
    await page.getByTestId('graph-panel-menu').getByText('Inspect', { exact: true }).click();

    // Inspect › Graph: the graph inspector docked; the paths through the bubble with their carriage.
    const panel = page.getByTestId('variants-panel');
    await expect(panel).toHaveAttribute('data-inspect-view', 'graph');
    const inspector = page.getByTestId('graph-inspector');
    await expect(inspector).toHaveCount(1);
    await expect(inspector).toHaveAttribute('data-docked', 'true');
    await expect(page.getByTestId('variants-inspect-graph').getByTestId('graph-inspector')).toBeVisible();
    const carried = page.locator('[data-testid="variants-graph-path"][data-status="carried"]');
    await expect(carried.first()).toBeVisible({ timeout: 120_000 });
    expect(Number((await carried.first().locator('td').last().textContent())?.replace(/,/g, ''))).toBeGreaterThan(0);
    await expect(page.locator('[data-testid="variants-graph-path"][data-status="absent"]').first()).toBeVisible();
    await expect(page.getByTestId('variants-graph-paths')).toHaveAttribute('data-zygosity', 'heterozygous');
    await expect(page.getByTestId('variants-card-seen-as').filter({ hasText: 'GRAPH' })).toHaveCount(1, { timeout: 60_000 });
    // The card counts the lifted dataset's carriers (the lift rule) and the graph paths' (the graph rule).
    // (Heterozygous: the lifted haplotype that carries it has carriers.)
    await expect(page.locator('[data-testid="variants-card-carrier-row"][data-source="lifted"] [data-testid="variants-card-carrier-counts"]')).toContainText(/^[1-9][\d,]* carriers/, { timeout: 120_000 });
    await expect(page.locator('[data-testid="variants-card-carrier-row"][data-source="graph"] [data-testid="variants-card-carrier-counts"]')).toContainText('carriers', { timeout: 120_000 });
    // Copy sequence: the carried graph allele's bases.
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: server.baseUrl });
    await page.getByTestId('variants-card-copy').click();
    await expect(page.getByTestId('variants-card-note')).toContainText(`Copied ${het.bp.toLocaleString('en-US')} bases`, { timeout: 60_000 });
    await shot(page, 'v4-graph-docked.png');
    // Go to: the view centres on it.
    await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setViewport('chr3', 128_650_000, 128_652_000));
    await page.getByTestId('variants-card-goto').click();
    await expect.poll(() => page.evaluate(p => { const s = (window as any).__FIBERBROWSER_STORE__.getState(); return s.start <= p && s.end >= p && s.end - s.start <= 10_000; }, het.position)).toBe(true);
    await page.evaluate(([a, b]) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport('chr3', a, b), [het.position - 1500, het.position + 1500] as const);

    // Reads + Graph on the aligned dataset's insertion (mock 03): the lens and the paths together.
    if (nativeId) {
      // The aligned dataset in the page too (a panel below the graph), as mock 03.
      await page.evaluate(d => (window as any).__FIBERBROWSER_STORE__.getState().addDataset({ ...(d as object), label: 'Sample A · aligned' }), nativeDataset);
      const svs = await (await page.request.post(`${server.baseUrl}/api/variants/svs`, { data: { dataset_id: nativeId, chrom: 'chr3',
        start: het.position - 1500, end: het.position + 1500, min_len: 50 } })).json();
      const sv = (svs.clusters as any[]).filter(c => c.t === 'I').sort((a, b) => Math.abs(a.ref - het.position) - Math.abs(b.ref - het.position))[0];
      if (sv && Math.abs(sv.ref - het.position) <= 100) {
        await setVariants(page, { tab: 'inspect', inspect: { view: 'reads+graph' }, focus: { kind: 'sv', source: nativeId, id: `I:${sv.ref}:${sv.len}`,
          datasetId: nativeId, chrom: 'chr3', start: sv.ref, end: sv.ref + 1, label: `INS ${sv.len}` } },
          { insertionLens: { datasetId: nativeId, chrom: 'chr3', pos: sv.ref, ref: sv.ref, len: sv.len, tolerance: 50,
            lenMin: Math.floor(sv.len * 0.8), lenMax: Math.ceil(sv.len * 1.2), flank: 1000, anchor: 'consensus' } });
        await expect(page.getByTestId('insertion-lens')).toBeVisible();
        await expect(page.getByTestId('insertion-lens-carriers')).toBeVisible({ timeout: 120_000 });
        await expect(page.getByTestId('variants-inspect-reads-graph').locator('[data-testid="variants-graph-path"][data-status="carried"]').first()).toBeVisible({ timeout: 120_000 });
        await expect(page.getByTestId('variants-inspect-view-reads+graph')).toHaveAttribute('aria-pressed', 'true');
        await page.waitForTimeout(1500);
        await shot(page, 'v4-reads-graph.png');
      }
    }

    // Graph › Identify this allele → Sequence identifies the carried allele's bases.
    await page.getByTestId('variants-inspect-view-graph').click();
    await expect(page.getByTestId('variants-graph-identify-allele').first()).toBeEnabled({ timeout: 60_000 });
    await page.getByTestId('variants-graph-identify-allele').first().click();
    await expect(panel).toHaveAttribute('data-inspect-view', 'sequence');
    await expect(page.getByTestId('variants-sequence-allele')).toContainText(`${het.bp.toLocaleString('en-US')} bp graph allele`);
    await page.waitForTimeout(3000);
    await shot(page, 'v4-sequence-allele.png');

    // Evidence on the lifted dataset: the difference at the insertion, the assembly inspection docked.
    const diffs = await (await page.request.get(`${server.baseUrl}/api/lift/differences?dataset_id=${encodeURIComponent(lifted.id)}&lift_key=${encodeURIComponent(lifted.key)}&chrom=chr3&start=${het.position - 200}&end=${het.position + 200}&min_bp=300`)).json();
    const d = (diffs.items as any[]).find(x => x.kind === 'insertion');
    expect(d, 'a lift difference at the insertion').toBeTruthy();
    await setVariants(page, { tab: 'inspect', inspect: { view: 'evidence' }, focus: { kind: 'var-diff', source: `browser:diff:${lifted.id}`, id: d.id,
      datasetId: lifted.id, chrom: 'chr3', start: d.t_start, end: d.t_end, label: `${d.hap_label} insertion` } });
    const assembly = page.getByTestId('live-lift-diff-popover');
    await expect(assembly).toHaveAttribute('data-docked', 'true', { timeout: 60_000 });
    await expect(assembly).toHaveCount(1);
    await expect(assembly.getByRole('button', { name: 'Load molecule calls' })).toBeVisible({ timeout: 60_000 });
    await shot(page, 'v4-evidence-lifted.png');
    // Show <dataset> as graph: that panel's view mode (off: linear; on: the graph again).
    await page.getByTestId('variants-inspect-view-graph').click();
    const showLifted = page.locator(`[data-testid="variants-graph-show-as-graph"][data-dataset="${lifted.id}"] input`);
    const toggle = showLifted;
    await expect(toggle).toBeChecked({ timeout: 60_000 });
    await toggle.uncheck();
    await expect.poll(() => get<number>('s => s.panels.filter(p => p.viewMode === "graph").length')).toBe(0);
    await showLifted.check();
    await expect.poll(() => get<number>('s => s.panels.filter(p => p.viewMode === "graph").length'), { timeout: 60_000 }).toBe(1);
    expect(errors).toEqual([]);
  } finally {
    await stopServer(server);
  }
});
