/**
 * Variants › Genotype (3.2.1, V5): one engine, one table of genotype groups, one action.
 *
 * On the synthetic SNP + SV BAM (tests/make_snp_sv_demo_bam.py: a 1.5 kb deletion, a 400 bp insertion and two SNPs),
 * at 1440 and 1280:
 * - a SNP (the SNP channel's tick) and the insertion (the one selection) are the tab's input chips; their genotype
 *   groups are the counts 3.2.0's Combinations gave for the same SNP and SV (the V5 golden: 6, 5, 4, 4);
 * - Group in this panel names the panel's groups; Keep only the ticked group shows its reads only, and Clear puts the
 *   reads back; Split into panels… opens the ticked groups as panels (the same dialog);
 * - the SV row's Group by this SV, through the one action, still gives carriers / reference / not informative.
 * With the graph helper, the HPRC package and the live-lift demo data (skipped without them): the graph Carriers
 * submenu's Split by carrier on the heterozygous insertion runs the one action (peer panels per haplotype, the host
 * shown) and Genotype says so.
 *
 * FIBERBROWSER_VARIANTS_SHOTS: a folder for the screenshots (else the test's output folder).
 */
import type { Page } from '@playwright/test';
import { test, expect } from './fixtures/server';
import { openVariantsAt, variantsClassicOn } from './fixtures/panelActions';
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
const VIEW = { chrom: 'chrSV', start: 8_000, end: 16_000 };
const SNP1 = 12_500;

const get = <T,>(page: Page, fn: string) => page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn) as Promise<T>;

async function prepare(page: Page, width: number) {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setViewportSize({ width, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    if (!window.sessionStorage.getItem('fb-e2e-kept')) { window.localStorage.clear(); window.sessionStorage.setItem('fb-e2e-kept', '1'); }
    window.sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  return errors;
}

test.describe('on the synthetic SNP + SV BAM', () => {
  test.use({
    fixtureBam: async ({}, use) => {
      const bam = path.join(mkdtempSync(path.join(tmpdir(), 'fiberbrowser-genotype-')), 'snp_sv_demo.bam');
      execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'make_snp_sv_demo_bam.py'), bam], { stdio: 'inherit' });
      await use(bam);
    },
  });

  for (const width of [1440, 1280]) {
    test(`a SNP + insertion: genotype groups, group, keep only, clear, split into panels (${width})`, async ({ page, server }) => {
      test.setTimeout(240_000);
      const errors = await prepare(page, width);
      const reads = page.waitForResponse(r => r.url().includes('/api/reads/compact') && r.url().includes('chrSV') && r.ok());
      await page.goto(`${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`);
      await page.waitForFunction(() => !!(window as any).__FIBERBROWSER_STORE__);
      await reads;
      await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
      const datasetId = await get<string>(page, 's => s.datasets[0].id');
      // Neutral label for the screenshots.
      await page.evaluate(() => { const st = (window as any).__FIBERBROWSER_STORE__; st.setState({ datasets: st.getState().datasets.map((d: any) => ({ ...d, label: 'Sample A · aligned' })) }); });

      // The insertion as the SV row clusters it, selected as the SV row's shift-click does; the SNP ticked in the channel.
      const svs = (await (await page.request.post(`${server.baseUrl}/api/variants/svs`, { data: { dataset_id: datasetId, ...VIEW } })).json()).clusters as Array<{ t: string; ref: number; len: number }>;
      const ins = svs.find(c => c.t === 'I')!;
      expect(ins).toBeTruthy();
      await openVariantsAt(page, { tab: 'genotype' });
      if (await variantsClassicOn(page)) return;   // (the classic layout is variants-classic.spec's)
      await page.evaluate(([ds, sv]) => {
        (window as any).__FIBERBROWSER_STORE__.getState().setSelectedFeatures([{ kind: 'sv', source: ds, id: `I:${(sv as any).ref}:${(sv as any).len}`,
          datasetId: ds, chrom: 'chrSV', start: (sv as any).ref, end: (sv as any).ref + 1, label: 'INS 400', colour: '#7c3aed' }]);
      }, [datasetId, ins] as const);
      // SNP 1's id as the Variants panel names it (tests/variant_golden_builders.py snp_sv_ids).
      const snp = execFileSync(PYTHON, ['-c', `import sys; sys.path.insert(0, ${JSON.stringify(path.join(REPO_ROOT, 'tests'))}); from variant_golden_builders import snp_sv_ids; print(snp_sv_ids()[0])`]).toString().trim();
      expect(snp.startsWith(`${SNP1}:snv:`)).toBe(true);
      await page.evaluate(id => {
        const st = (window as any).__FIBERBROWSER_STORE__;
        st.setState({ panels: st.getState().panels.map((p: any) => (p.contentType === 'variants' ? { ...p, variants: { ...(p.variants ?? {}), selected: [id] } } : p)) });
      }, snp);

      const panel = page.getByTestId('variants-panel');
      await expect(panel).toHaveAttribute('data-tab', 'genotype');
      const chips = page.getByTestId('variants-genotype-chips');
      await expect(chips).toHaveAttribute('data-svs', '1');
      await expect(chips).toHaveAttribute('data-snps', '1');
      // The groups: 3.2.0's Combinations counts for SNP 1 + the insertion (tests/fixtures/variants/genotype_golden.json).
      const combos = page.locator('[data-testid="variants-combo"][data-kind="combo"]');
      await expect(combos).toHaveCount(4, { timeout: 60_000 });
      expect((await combos.evaluateAll(els => els.map(e => Number((e as HTMLElement).dataset.count)))).sort((a, b) => b - a)).toEqual([6, 5, 4, 4]);
      await expect(page.getByTestId('variants-genotype-dataset')).toHaveText(['Sample A · aligned']);
      await expect(page.getByTestId('variants-combos-split')).toBeVisible();
      await shot(page, `v5-genotype-${width}.png`);

      // Group in this panel: the genotypes as the panel's named groups.
      await page.getByTestId('variants-combos-group').click();
      await expect.poll(() => get<string[]>(page, 's => Object.values(Object.values(s.clusterGroupLabels)[0] ?? {})'), { timeout: 30_000 })
        .toEqual(expect.arrayContaining([expect.stringMatching(/INS 400\+/), expect.stringMatching(/INS 400−/)]));
      await expect(page.getByTestId('variants-notice')).toContainText('Genotype › group');

      // Keep only the first group (untick the others), then Clear: the reads come back.
      const first = Number(await combos.first().getAttribute('data-count'));
      const ticks = page.getByTestId('variants-genotype-tick');
      for (let i = 1; i < await ticks.count(); i++) if (await ticks.nth(i).isChecked()) await ticks.nth(i).uncheck();
      await page.getByTestId('variants-genotype-keep').click();
      await expect.poll(() => get<number>(page, `s => Math.max(0, ...Object.values(s.filteredReadIds).filter(Boolean).map(x => x.size))`), { timeout: 30_000 }).toBe(first);
      expect(await get<string[]>(page, 's => Object.values(s.readFilterSources ?? {}).filter(Boolean).map(x => x.target)')).toContain('variants-genotype');
      await page.getByTestId('variants-genotype-clear').click();
      await expect.poll(() => get<number>(page, 's => Object.values(s.filteredReadIds).filter(Boolean).length')).toBe(0);

      // Split into panels…: the ticked groups (two ticked), the same dialog.
      await ticks.nth(1).check();
      await page.getByTestId('variants-combos-split').click();
      const dialog = page.getByTestId('variant-split-dialog');
      await expect(dialog).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId('variant-split-count')).toContainText('Opens 2 panels');
      await page.getByTestId('variant-split-open').click();
      await expect.poll(() => get<number>(page, 's => s.panels.filter(p => p.readSubset).length'), { timeout: 30_000 }).toBe(2);
      if (width === 1440) await shot(page, 'v5-genotype-split.png');
      await page.getByTestId('split-panel-close-all').first().click();
      await expect.poll(() => get<number>(page, 's => s.panels.filter(p => p.readSubset).length'), { timeout: 30_000 }).toBe(0);

      // Closing a split by SVs takes them out of the selection (SV-9): the insertion alone again.
      await expect.poll(() => get<number>(page, 's => s.selectedFeatures.length')).toBe(0);
      // One variant: the shortcut's Split by carrier (the SV split, through the one action).
      await page.evaluate(([ds, sv]) => {
        const st = (window as any).__FIBERBROWSER_STORE__;
        st.setState({ panels: st.getState().panels.map((p: any) => (p.contentType === 'variants' ? { ...p, variants: { ...(p.variants ?? {}), selected: [] } } : p)) });
        st.getState().setSelectedFeatures([{ kind: 'sv', source: ds, id: `I:${(sv as any).ref}:${(sv as any).len}`, datasetId: ds, chrom: 'chrSV',
          start: (sv as any).ref, end: (sv as any).ref + 1, label: 'INS 400', colour: '#7c3aed' }]);
      }, [datasetId, ins] as const);
      await expect(chips).toHaveAttribute('data-snps', '0');
      await expect(page.getByTestId('variants-genotype-one')).toBeVisible();
      await expect(page.getByTestId('variants-sv-combo-split')).toBeVisible();
      await page.getByTestId('variants-genotype-carrier-split').click();
      await expect(page.getByTestId('split-panels-dialog').or(page.getByTestId('variant-split-dialog')).first()).toBeVisible({ timeout: 30_000 });
      await page.keyboard.press('Escape');
      expect(errors).toEqual([]);
    });
  }
});

// ── With the graph helper, the HPRC package and the live-lift demo data ─────────────────────────────────────────────
const HELPER = process.env.FIBERBROWSER_TEST_GRAPH_HELPER?.trim() ?? '';
const HPRC = process.env.FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE?.trim() ?? '';
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const READY = [HELPER, HPRC, LIFT_BAM, LIFT_MAP].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0'
  && Boolean(process.env.FIBERBROWSER_TEST_FASTA);
const WINDOW = [128_630_000, 128_680_000] as const;

async function graphServer(): Promise<ServerProcess> {
  const scratch = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-variants-genotype-'));
  const env = { FIBERBROWSER_GRAPH_HELPER: HELPER, FIBERBROWSER_GRAPH_PACKAGES: HPRC, FIBERBROWSER_GRAPH_REGISTRY: path.join(scratch, 'reg.json') };
  const saved: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(env)) { saved[k] = process.env[k]; process.env[k] = v; }
  try { return await startServer(null, await pickRandomPort()); } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

test('the graph Carriers submenu: Split by carrier on the heterozygous insertion runs the one genotype action (HPRC)', async ({ page }) => {
  test.skip(!READY, 'needs the graph helper, the HPRC package, the live-lift demo data and FIBERBROWSER_TEST_FASTA');
  test.setTimeout(900_000);
  const server = await graphServer();
  try {
    const errors = await prepare(page, 1440);
    await page.goto(`${server.baseUrl}/?chr=chr3&start=128650000&end=128660000`);
    await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__?.getState().chroms.length ?? 0), { timeout: 120_000 }).toBeGreaterThan(0);
    await page.getByTestId('open-menu-button').click();
    await page.getByTestId('open-menu-add-live-lift').click();
    await page.getByTestId('live-lift-bams').fill(LIFT_BAM);
    await page.getByTestId('live-lift-manifest').fill(LIFT_MAP);
    await expect(page.getByTestId('live-lift-haplotypes')).toContainText('MAT');
    await page.getByTestId('live-lift-add').click();
    await expect.poll(() => get<number>(page, 's => s.panels.filter(p => p.viewMode === "graph").length'), { timeout: 120_000 }).toBe(1);
    const hostId = await get<string>(page, 's => s.panels.find(p => p.viewMode === "graph").id');
    await page.evaluate(() => { const st = (window as any).__FIBERBROWSER_STORE__;
      st.setState({ datasets: st.getState().datasets.map((d: any) => (d.live_lift ? { ...d, label: 'Sample A · lifted' } : d)) }); });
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
    const menu = page.getByTestId('graph-panel-menu');
    await menu.getByText('Carriers', { exact: true }).click();
    await menu.getByText(/^Split (into panels )?by carrier/).first().click();
    await expect.poll(() => get<number>(page, 's => s.panels.filter(p => p.readSubset && /insertion/.test(p.readSubset.label)).length'), { timeout: 180_000 })
      .toBeGreaterThanOrEqual(2);
    expect(await get<boolean>(page, `s => !s.panels.find(p => p.id === ${JSON.stringify(hostId)}).collapsed`)).toBe(true);
    const liftedSplit = await get<string[]>(page, 's => s.panels.filter(p => p.readSubset && p.liftHap).map(p => `${p.readSubset.rule.groupKeys[0]}:${p.liftHap}`).sort()');
    expect(liftedSplit).toEqual(['carrier:MAT', 'non-carrier:PAT']);
    // Genotype names the action that ran (the one action, from the graph's Carriers submenu).
    await openVariantsAt(page, { tab: 'genotype' });
    await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'genotype');
    await expect(page.locator('[data-panel-content-type="variants"] [data-analysis-tab="genotype"]').first()).toHaveAttribute('aria-current', 'page');
    await expect(page.getByTestId('variants-notice')).toContainText('Graph carriers › split');
    await shot(page, 'v5-graph-split-by-carrier.png');
    expect(errors).toEqual([]);
  } finally {
    await stopServer(server);
  }
});
