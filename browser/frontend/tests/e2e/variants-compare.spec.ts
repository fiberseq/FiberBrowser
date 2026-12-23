/**
 * Variants › Compare (3.2.1 V6): carriers vs non-carriers, docked.
 *
 * - A native SV on the synthetic SV BAM (tests/make_sv_demo_bam.py: a 400 bp insertion and a 1.5 kb deletion on chrSV)
 *   and a second aligned dataset (a ~60% subset, renamed reads): Find › the insertion's row menu › Compare › opens
 *   Compare on it; the docked card's numbers equal the server's Python twin (POST /api/variants/quantify with compute)
 *   to 1e-9; the deletion offers its junction and flanks only; the hand-offs open Hub › Quantify (comparison = the
 *   selection), Differential (the two datasets) and Associate (M1, the SV set as A), or say why with the hub off.
 * - A graph insertion through the HG002 slice (skipped without the graph helper, the HPRC package and the live-lift
 *   demo data): right-click › Quantify this insertion… opens Variants › Compare with the graph Quantify card docked;
 *   its numbers are the 3.2.0 floating card's (tests/fixtures/variants/compare_graph_golden.json, recorded on the
 *   unchanged 3.2.0 server with the same datasets and defaults).
 *
 * FIBERBROWSER_E2E_SHOTS (a folder): the screenshots at 1440×900 (mock 05).
 */
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { hubFlagOn, openVariantsAt } from './fixtures/panelActions';
import { pickRandomPort, startServer, stopServer, type ServerProcess } from './fixtures/server';

const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const PYTHON = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python';
const VIEW = { chrom: 'chrSV', start: 8_000, end: 16_000 };
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS?.trim();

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

let SV_BAM = '';
test.use({
  fixtureBam: async ({}, use) => {
    const dir = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v6-compare-'));
    SV_BAM = path.join(dir, 'sv_demo.bam');
    execFileSync(PYTHON, [path.join(REPO_ROOT, 'tests', 'make_sv_demo_bam.py'), SV_BAM], { stdio: 'inherit' });
    await use(SV_BAM);
  },
});

function subsetBam(): string {
  const out = path.join(path.dirname(SV_BAM), 'sv_subset.bam');
  const run = spawnSync(PYTHON, ['-c', COPY_SCRIPT, SV_BAM, out], { encoding: 'utf-8' });
  if (run.status !== 0 || !existsSync(`${out}.bai`)) throw new Error(`could not write the second BAM: ${(run.stderr || run.error?.message || '').trim()}`);
  return out;
}

const store = <T,>(page: Page, fn: (s: any) => T) => page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function open(page: Page, url: string, datasets: number) {
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.removeItem('fiberbrowser_variants_classic');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.goto(url);
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 60_000 }).toBe(datasets);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 60_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
}

type Cell = [string, string, number | null, number | null, number | null, number | null];
const cellsOf = async (page: Page, prefix: string) => JSON.parse((await page.getByTestId(`${prefix}-cells`).getAttribute('data-cells'))!) as Cell[];

function sameNumbers(got: Cell[], want: Cell[], where: string) {
  expect(got.length, where).toBe(want.length);
  for (const w of want) {
    const g = got.find(c => c[0] === w[0] && c[1] === w[1]);
    expect(g, `${where}: ${w[0]} ${w[1]}`).toBeTruthy();
    expect(g![5], `${where}: n of ${w[0]} ${w[1]}`).toBe(w[5]);
    for (const k of [2, 3, 4] as const) {
      const a = g![k], b = w[k];
      if (a == null || b == null) expect(a, `${where} ${w[0]} ${w[1]} [${k}]`).toBe(b);
      else expect(Math.abs(a - b), `${where} ${w[0]} ${w[1]} [${k}]`).toBeLessThanOrEqual(1e-9 * Math.max(1, Math.abs(b)));
    }
  }
}

for (const width of [1440, 1280]) {
  test(`Compare a native SV: docked card = the Python twin, a deletion at its junction, hand-offs to the hub (${width} px)`, async ({ page, server }) => {
    test.setTimeout(420_000);
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.setViewportSize({ width, height: 900 });
    const added = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: subsetBam(), label: 'Sample B' } })).json();
    expect(added.success, JSON.stringify(added)).toBe(true);
    await open(page, `${server.baseUrl}/?chr=${VIEW.chrom}&start=${VIEW.start}&end=${VIEW.end}`, 2);
    const hub = await hubFlagOn(page);
    const [first, second] = await store(page, s => s.datasets.map((d: any) => d.id as string));

    // Find › the insertion's row menu › Compare ›.
    await openVariantsAt(page, { tab: 'find' });
    const ins = page.locator('[data-testid="variants-sv"][data-sv^="I:"]');
    await expect(ins).toHaveCount(1, { timeout: 60_000 });
    const quant = page.waitForResponse(r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST');
    await ins.getByTestId('variants-find-row-menu').click();
    await page.getByTestId('variants-find-compare').click();
    const response = await quant;
    expect(response.ok(), await response.text()).toBe(true);
    const panel = page.getByTestId('variants-panel');
    await expect(panel).toHaveAttribute('data-tab', 'compare');
    await expect(page.getByTestId('variants-compare')).toHaveAttribute('data-subject', 'variant');
    const card = page.getByTestId('variant-quant-card');
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
    await expect(card).toHaveAttribute('data-docked', 'true');
    await expect(page.getByTestId('variant-quant-counts')).toContainText('carriers');
    await expect(page.getByTestId('variant-quant-profile')).toBeVisible();
    // Both datasets compared: carriers and non-carriers of each (each dataset's own SV cluster from the Find row).
    const asked = response.request().postDataJSON();
    expect(asked.datasets.map((d: any) => d.dataset_id)).toEqual([first, second]);
    expect(Number(await page.getByTestId('quant-result').getAttribute('data-groups'))).toBe(4);
    if (SHOTS && width === 1440) {
      mkdirSync(SHOTS, { recursive: true });
      await page.mouse.move(5, 300);
      await page.screenshot({ path: path.join(SHOTS, 'v6_01_compare_native_insertion.png') });
      // Below: the profile along the insertion and "Take it further".
      await page.getByTestId('variants-compare-handoffs').scrollIntoViewIfNeeded();
      await page.screenshot({ path: path.join(SHOTS, 'v6_01b_profile_and_handoffs.png') });
    }

    // The browser = the headless twin (the same request with compute): every cell to 1e-9.
    const twin = await (await page.request.post(`${server.baseUrl}/api/variants/quantify`, { data: { ...asked, compute: true } })).json();
    sameNumbers(await cellsOf(page, 'variant-quant'), twin.result.cells.map((c: any) => [c.measure, c.group, c.value, c.lo, c.hi, c.n]), 'native insertion');
    const shown = (await page.getByTestId('variant-quant-counts').textContent())!.replace(/,/g, '');
    expect(shown).toContain(`${twin.counts.carrier} carriers · ${twin.counts['non-carrier']} non-carriers · ${twin.counts['not covering']} not covering`);

    // Parts and the true-bp profile axis; the bound follows.
    await page.getByTestId('variant-quant-part').selectOption('junction');
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
    await expect(page.getByTestId('variants-compare-variant')).toHaveAttribute('data-part', 'junction');
    await page.getByTestId('variant-quant-axis-bp').click();
    await expect(page.getByTestId('variant-quant-profile')).toHaveAttribute('data-axis', 'bp', { timeout: 120_000 });

    // The deletion: junction or flanks only, with the reason.
    await openVariantsAt(page, { tab: 'find' });
    const del = page.locator('[data-testid="variants-sv"][data-sv^="D:"]');
    await del.getByTestId('variants-find-row-menu').click();
    await page.getByTestId('variants-find-compare').click();
    await expect(page.getByTestId('variants-compare-variant')).toHaveAttribute('data-deletion', 'true');
    await expect(page.getByTestId('variant-quant-deletion-note')).toContainText('no inserted sequence');
    expect(await page.getByTestId('variant-quant-part').locator('option').evaluateAll(o => o.map(e => (e as HTMLOptionElement).value))).toEqual(['junction', 'flanks']);
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
    if (SHOTS && width === 1440) { await page.mouse.move(5, 300); await page.screenshot({ path: path.join(SHOTS, 'v6_02_compare_native_deletion.png') }); }

    // Hand-offs. Differential: the two pooled datasets, the selection as features.
    await page.getByTestId('variants-compare-hub-differential').click();
    expect(await store(page, s => s.hubCompare.diff?.diff && [s.hubCompare.diff.diff.features, s.hubCompare.diff.diff.sideA, s.hubCompare.diff.diff.sideB]))
      .toEqual(['hub-selection', [first], [second]]);
    if (hub) {
      await expect(page.getByTestId('hub-diff-keep')).toBeVisible({ timeout: 60_000 });
      await page.getByTestId('workspace-browser').click();
    } else {
      await expect(page.getByTestId('variants-compare-handoff-note')).toContainText('Feature hub workspace is turned off');
    }
    // Hub › Quantify: comparison = the selection, with the compared SV in it.
    await page.getByTestId('variants-compare-hub-quantify').click();
    expect(await store(page, s => s.windowQuant.spec.comparison)).toBe('selection');
    expect(await store(page, s => s.selectedFeatures.filter((f: any) => f.kind === 'sv' && f.hubHit?.stateSpec).length)).toBeGreaterThan(0);
    if (hub) {
      await expect(page.getByTestId('hub-quant')).toHaveAttribute('data-comparison', 'selection', { timeout: 60_000 });
      await expect(page.getByTestId('hub-quant-genotype')).toBeVisible();
      if (SHOTS && width === 1440) await page.screenshot({ path: path.join(SHOTS, 'v6_03_handoff_hub_quantify.png') });
      await page.getByTestId('workspace-browser').click();
    } else {
      await expect(page.getByTestId('variants-compare-handoff-note')).toContainText('Feature hub workspace');
    }
    // Associate with a class: M1 with the SV set as A.
    await page.getByTestId('variants-compare-hub-associate').click();
    expect(await store(page, s => s.featureHub.ui.tab)).toBe('assoc');
    await expect(page.getByTestId('assoc-mode')).toHaveValue('M1', { timeout: 60_000 });
    await expect(page.getByTestId('assoc-a')).toHaveValue('browser:sv');
    if (hub) await page.getByTestId('workspace-browser').click();
    expect(errors).toEqual([]);
  });
}

// ── A graph insertion through the HG002 slice ───────────────────────────────

const HELPER = process.env.FIBERBROWSER_TEST_GRAPH_HELPER?.trim() ?? '';
const HPRC = process.env.FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE?.trim() ?? '';
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const NATIVE = process.env.FIBERBROWSER_TEST_LIFT_NATIVE ?? '';
const GRAPH_READY = [HELPER, HPRC, LIFT_BAM, LIFT_MAP, NATIVE].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0'
  && Boolean(process.env.FIBERBROWSER_TEST_FASTA);
const WINDOW = [128_630_000, 128_680_000] as const;

async function graphServer(): Promise<ServerProcess> {
  const scratch = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-v6-graph-'));
  const env = { FIBERBROWSER_GRAPH_HELPER: HELPER, FIBERBROWSER_GRAPH_PACKAGES: HPRC, FIBERBROWSER_GRAPH_REGISTRY: path.join(scratch, 'reg.json') };
  const saved: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(env)) { saved[k] = process.env[k]; process.env[k] = v; }
  try { return await startServer(null, await pickRandomPort()); } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

test('Compare a graph insertion (HG002): Quantify this insertion… docks the card in Variants › Compare with 3.2.0\'s numbers', async ({ page }) => {
  test.skip(!GRAPH_READY, 'needs the graph helper, the HPRC package, the live-lift demo data (with its aligned BAM) and FIBERBROWSER_TEST_FASTA');
  test.setTimeout(900_000);
  const golden = JSON.parse(readFileSync(path.join(REPO_ROOT, 'tests/fixtures/variants/compare_graph_golden.json'), 'utf8'));
  const server = await graphServer();
  try {
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.addInitScript(() => {
      (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
      (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
      localStorage.clear();
      sessionStorage.clear();
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    });
    // The datasets as the golden was recorded on 3.2.0 (the same requests, the server's defaults).
    const native = await (await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: NATIVE, label: 'Sample A aligned' } })).json();
    expect(native.success, JSON.stringify(native)).toBe(true);
    const lifted = await (await page.request.post(`${server.baseUrl}/api/lift/datasets`, { data: { paths: [LIFT_BAM], manifest: LIFT_MAP, label: 'Sample A lifted' } })).json();
    expect(lifted.success, JSON.stringify(lifted)).toBe(true);
    const liftedId = lifted.dataset.id as string;
    const nativeId = native.dataset?.id ?? native.dataset_id ?? native.id;
    expect(nativeId, JSON.stringify(native)).toBeTruthy();
    await page.goto(`${server.baseUrl}/?chr=chr3&start=128650000&end=128660000`);
    await expect.poll(() => store(page, s => s.chroms.length), { timeout: 120_000 }).toBeGreaterThan(0);
    // 3.2.0's analyses had no Min footprints threshold (3.1.3: every analysis follows the read filters, default 5,
    // which leaves out one under-called aligned read here): the same reads as the golden, every called read.
    await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setMinFootprints(0));
    const regs = (await (await page.request.get(`${server.baseUrl}/api/graph/registrations`)).json()).registrations;
    const reg = regs[0];
    const base = { registration_id: reg.id, revisions: reg.revisions };
    const feats = (await (await page.request.post(`${server.baseUrl}/api/graph/features`, { data: { ...base, target: 'grch38_chr3',
      start: WINDOW[0], end: WINDOW[1], min_bp: 300 } })).json()).features as Array<{ id: string; zygosity: string; bp: number; position: number }>;
    const het = feats.find(f => f.zygosity === 'heterozygous')!;
    expect(het.bp).toBe(golden.feature.bp);
    await page.evaluate(([a, b]) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport('chr3', a, b), [het.position - 1500, het.position + 1500] as const);

    // A graph host when the page has one (the lifted dataset in graph mode): right-click › Quantify this insertion….
    // Otherwise (the page opened its datasets linear) the menu's own action: openGraphQuantFor's route.
    const hostId = await store(page, s => s.panels.find((p: any) => p.viewMode === 'graph')?.id ?? null);
    let viaMenu = false;
    if (hostId) {
      const graph = page.locator(`[data-testid="graph-host-body"][data-panel-id="${hostId}"] [data-testid="graph-panel"]`);
      await expect.poll(async () => Number(await graph.getAttribute('data-graph-reads') || 0), { timeout: 120_000 }).toBeGreaterThan(20);
      const at = await page.evaluate(([pid, p]) => {
        const e = (window as any).__FIBERBROWSER_GRAPH_SCENES__?.[pid as string];
        const h = e?.scene?.hits.filter((x: any) => (x.payload.kind === 'slot' || x.payload.kind === 'allele')
          && [p, (p as number) - 1].includes(x.payload.group?.target?.start) && x.x1 - x.x0 > 2).at(-1);
        return h ? { x: (h.x0 + h.x1) / 2 + e.offset, y: (h.y0 + h.y1) / 2 } : null;
      }, [hostId, het.position] as const);
      if (at) {
        const canvas = graph.getByTestId('graph-panel-canvas');
        const box = (await canvas.boundingBox())!;
        const css = await canvas.evaluate((c: HTMLCanvasElement) => c.clientWidth);
        await page.mouse.click(box.x + at.x * (box.width / css), box.y + at.y * (box.width / css), { button: 'right' });
        await page.getByTestId('graph-panel-menu').getByText('Quantify this insertion…').click();
        viaMenu = true;
      }
    }
    if (!viaMenu) {
      // From Python (set_graph_quant(open=True)): the same route opens Variants › Compare.
      await page.request.post(`${server.baseUrl}/api/jupyter/settings`, { data: { graph_carriers: { op: 'settings', open: true, feature: het.id,
        registration_id: reg.id, revisions: reg.revisions, contig: 'chr3', bp: het.bp } } });
      await expect.poll(() => store(page, s => s.graphQuant.open?.ref.id ?? null), { timeout: 60_000 }).toBe(het.id);
    }
    await expect(page.getByTestId('variants-panel')).toHaveAttribute('data-tab', 'compare', { timeout: 60_000 });
    const card = page.getByTestId('graph-quant-card');
    await expect(card).toHaveAttribute('data-docked', 'true');
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 300_000 });
    await expect(card).toHaveAttribute('data-feature', het.id);
    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true });
      await page.mouse.move(5, 300);
      await page.screenshot({ path: path.join(SHOTS, 'v6_04_compare_graph_insertion.png') });
      await page.getByTestId('graph-quant-profile-block').scrollIntoViewIfNeeded();
      await page.screenshot({ path: path.join(SHOTS, 'v6_05_graph_profile_along_insertion.png') });
    }
    // Opened from the graph's menu (the page shows the lifted dataset as a graph), not through the notebook route.
    expect(viaMenu).toBe(true);

    // 3.2.0's numbers: the old floating card's (its server twin on the base tree), cell for cell.
    const neutral = (g: string) => { const [, ds, st] = g.split(':'); return `${ds === liftedId ? 'lifted' : 'aligned'}:${st}`; };
    const cells = (await cellsOf(page, 'graph-quant')).map(c => [c[0], neutral(c[1]), c[2], c[3], c[4], c[5]] as Cell);
    sameNumbers(cells, golden.cells, 'graph insertion vs 3.2.0');
    expect(await store(page, s => s.graphQuant.settings.part)).toBe('interior');

    // The same insertion as a native SV (aligned) and a lift difference (lifted), through the route the docked card
    // asks: carriers vs non-carriers in both datasets (four groups), each dataset by the carrier façade's rule.
    const find = await (await page.request.post(`${server.baseUrl}/api/variants/find`, { data: { chrom: 'chr3', start: het.position - 2000,
      end: het.position + 2000, datasets: [nativeId, liftedId] } })).json();
    const row = (find.rows as any[]).find(r => r.kind === 'ins' && r.aliases.some((a: any) => a.source === 'sv' && a.dataset === nativeId)
      && r.aliases.some((a: any) => a.source === 'diff' && a.dataset === liftedId) && Math.abs(r.start - het.position) < 100);
    expect(row, JSON.stringify((find.rows as any[]).filter(r => Math.abs(r.start - het.position) < 200).map(r => [r.kind, r.start, r.seen_as]))).toBeTruthy();
    const sv = row.aliases.find((a: any) => a.source === 'sv' && a.dataset === nativeId);
    const df = row.aliases.find((a: any) => a.source === 'diff' && a.dataset === liftedId);
    const target = df.target ?? { target_id: df.id, revision: 1, target_type: 'geometry', chrom: 'chr3', ref_start: row.start, ref_end: row.end, alt_bp: df.alt_bp };
    const both = await page.request.post(`${server.baseUrl}/api/variants/quantify`, { data: { ref: { kind: 'sv', chrom: 'chr3', dataset_id: nativeId,
      sv: { t: 'I', ref: sv.ref, len: sv.len } }, datasets: [{ dataset_id: nativeId, sv: { t: 'I', ref: sv.ref, len: sv.len } }, { dataset_id: liftedId, target }],
      compute: true, options: { spanning: false } } });
    expect(both.ok(), await both.text()).toBe(true);
    const pair = await both.json();
    expect(pair.groups.map((g: any) => g.id).sort()).toEqual([`gc:${liftedId}:carrier`, `gc:${liftedId}:non-carrier`, `gc:${nativeId}:carrier`, `gc:${nativeId}:non-carrier`].sort());
    expect(pair.observations.map((o: any) => o.rule).sort()).toEqual(['lift_difference_reads', 'sv_events']);
    const facade = await (await page.request.post(`${server.baseUrl}/api/variants/carriers`, { data: { source: 'native', dataset_id: nativeId, chrom: 'chr3',
      start: sv.ref - 2000, end: sv.ref + 2000, t: 'I', ref: sv.ref, len: sv.len } })).json();
    const nob = pair.observations.find((o: any) => o.dataset === nativeId);
    expect(nob.counts.carrier + nob.clipped + nob.unmatched).toBeGreaterThanOrEqual(1);
    expect(nob.counts['non-carrier'] + nob.counts.carrier + nob.counts['not covering'] + nob.clipped + nob.unmatched)
      .toBe(facade.counts.carrier + facade.counts.non_carrier);
    // Hub › Quantify from a graph insertion: the hub's comparison is the selection; a graph bubble's per-read states come
    // from its hub hit (tick it in Find), which the notice says.
    await page.getByTestId('variants-compare-hub-quantify').click();
    expect(await store(page, s => s.windowQuant.spec.comparison)).toBe('selection');
    if (await hubFlagOn(page)) {
      await page.getByTestId('workspace-browser').click();
      await expect(page.getByTestId('variants-compare-handoff-note')).toContainText('tick this variant in Find');
    } else {
      await expect(page.getByTestId('variants-compare-handoff-note')).toContainText('Feature hub workspace is turned off');
    }
    // The floating host is classic-only: nothing over the reads.
    await expect(page.locator('[data-testid="graph-quant-card"]:not([data-docked="true"])')).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally {
    await stopServer(server);
  }
});
