/**
 * Graph carriers and Quantify on graph bounds (3.2 graph-panel interactions) with the real helper, the HPRC package
 * and the HG002 demo slice, in a real browser:
 *
 * - the heterozygous insertion of at least 300 bp in the slice is found by rule (/api/graph/features), not by a
 *   coordinate in this file;
 * - right-click → Quantify this insertion… opens the card: carriers × dataset, both datasets with carriers and
 *   non-carriers; its numbers equal the server's Python twin to 1e-9 (/api/graph/quantify with compute);
 * - the profile's axis toggle (scaled interior ⇄ true bp) is saved in the card's state;
 * - the toolbar's spanning reads checkbox changes which reads are judged;
 * - Carriers › Select carriers selects exactly the server's carriers in the graph's members; Keep only carriers and
 *   Clear; Split by carrier opens peer panels;
 * - the homozygous public AluY shows carriers only, with the note (no substitute comparison).
 *
 * Needs FIBERBROWSER_TEST_GRAPH_HELPER, FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE, FIBERBROWSER_TEST_LIFT_{BAM,MAP},
 * FIBERBROWSER_TEST_FASTA (chr3); FIBERBROWSER_TEST_LIFT_NATIVE adds the native dataset. FIBERBROWSER_GRAPH_SHOTS:
 * a folder for screenshots.
 */
import type { Page } from '@playwright/test';
import { test, expect } from './fixtures/nativeDialogs';
import { existsSync, mkdtempSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pickRandomPort, startServer, stopServer, type ServerProcess } from './fixtures/server';

const HELPER = process.env.FIBERBROWSER_TEST_GRAPH_HELPER?.trim() ?? '';
const HPRC = process.env.FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE?.trim() ?? '';
const LIFT_BAM = process.env.FIBERBROWSER_TEST_LIFT_BAM ?? '';
const LIFT_MAP = process.env.FIBERBROWSER_TEST_LIFT_MAP ?? '';
const NATIVE = process.env.FIBERBROWSER_TEST_LIFT_NATIVE ?? '';
const SHOTS = process.env.FIBERBROWSER_GRAPH_SHOTS?.trim();
const READY = [HELPER, HPRC, LIFT_BAM, LIFT_MAP].every(p => p && existsSync(p)) && process.env.FIBERBROWSER_LIVE_LIFT !== '0'
  && Boolean(process.env.FIBERBROWSER_TEST_FASTA);
const WINDOW = [128_630_000, 128_680_000] as const;   // the demo slice's graph window (the public AluY example is inside)

async function graphServer(): Promise<ServerProcess> {
  const scratch = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-graph-carriers-'));
  const env = { FIBERBROWSER_GRAPH_HELPER: HELPER, FIBERBROWSER_GRAPH_PACKAGES: HPRC, FIBERBROWSER_GRAPH_REGISTRY: path.join(scratch, 'reg.json') };
  const saved: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(env)) { saved[k] = process.env[k]; process.env[k] = v; }
  try { return await startServer(null, await pickRandomPort()); } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  }
}

const shot = async (page: Page, name: string) => {
  await page.screenshot({ path: SHOTS ? path.join(SHOTS, name) : test.info().outputPath(name) });
};

const store = (page: Page) => ({
  get: <T,>(fn: string) => page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn) as Promise<T>,
});

test('carriers of a heterozygous graph insertion: Quantify card = Python twin, axis, spanning, select, keep only, split (HPRC)', async ({ page }) => {
  test.skip(!READY, 'needs the graph helper, the HPRC package, the live-lift demo data and FIBERBROWSER_TEST_FASTA');
  test.setTimeout(900_000);
  const server = await graphServer();
  const s = store(page);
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
    await page.goto(`${server.baseUrl}/?chr=chr3&start=128650000&end=128660000`);
    await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__?.getState().chroms.length ?? 0), { timeout: 120_000 }).toBeGreaterThan(0);
    if (NATIVE && existsSync(NATIVE)) {
      const r = await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: NATIVE, label: 'sample_A (GRCh38)' } });
      expect(r.ok()).toBe(true);
      expect(await r.json(), 'the native dataset is added').toMatchObject({ success: true });
    }
    await page.getByTestId('open-menu-button').click();
    await page.getByTestId('open-menu-add-live-lift').click();
    await page.getByTestId('live-lift-bams').fill(LIFT_BAM);
    await page.getByTestId('live-lift-manifest').fill(LIFT_MAP);
    await expect(page.getByTestId('live-lift-haplotypes')).toContainText('MAT');
    await page.getByTestId('live-lift-add').click();
    await expect.poll(() => s.get<number>('s => s.panels.filter(p => p.viewMode === "graph").length'), { timeout: 120_000 }).toBe(1);
    const hostId = await s.get<string>('s => s.panels.find(p => p.viewMode === "graph").id');

    // The heterozygous insertion of at least 300 bp, found by rule; the AluY is the homozygous one.
    const regs = (await (await page.request.get(`${server.baseUrl}/api/graph/registrations`)).json()).registrations;
    const reg = regs[0];
    const base = { registration_id: reg.id, revisions: reg.revisions };
    const feats = (await (await page.request.post(`${server.baseUrl}/api/graph/features`, { data: { ...base, target: 'grch38_chr3',
      start: WINDOW[0], end: WINDOW[1], min_bp: 300 } })).json()).features as Array<{ id: string; zygosity: string; bp: number; position: number }>;
    const bindings = (await (await page.request.get(`${server.baseUrl}/api/graph/read_bindings?registration_id=${reg.id}`)).json()).bindings;
    const nativeBound = bindings.some((b: any) => b.kind === 'native' && Object.keys(b.paths).length);
    if (NATIVE && existsSync(NATIVE)) expect(nativeBound, JSON.stringify(bindings.map((b: any) => [b.kind, b.paths, b.problems]))).toBe(true);
    const het = feats.find(f => f.zygosity === 'heterozygous')!;
    const hom = feats.find(f => f.zygosity === 'homozygous' && f.bp > 2000)!;
    expect(het).toBeTruthy();
    expect(hom).toBeTruthy();
    expect(het.bp).toBeGreaterThanOrEqual(300);

    // Navigate there and right-click the insertion.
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
    const point = async () => {
      const at = (await hit())!;
      const box = (await canvas.boundingBox())!;
      const css = await canvas.evaluate((c: HTMLCanvasElement) => c.clientWidth);
      return { x: box.x + at.x * (box.width / css), y: box.y + at.y * (box.width / css) };
    };
    let pt = await point();
    await page.mouse.click(pt.x, pt.y, { button: 'right' });
    const menu = page.getByTestId('graph-panel-menu');
    await expect(menu.getByText('Quantify this insertion…')).toBeVisible();
    await shot(page, 'gc-01-insertion-menu.png');
    await menu.getByText('Quantify this insertion…').click();

    const card = page.getByTestId('graph-quant-card');
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 300_000 });
    await expect(card).toHaveAttribute('data-feature', het.id);
    await expect(card.getByTestId('graph-quant-counts')).toContainText('carriers');
    const groups = await card.getByTestId('quant-result').getAttribute('data-groups');
    expect(Number(groups)).toBe(NATIVE && existsSync(NATIVE) ? 4 : 2);
    await expect(card.getByTestId('graph-quant-note')).toHaveCount(0);
    await shot(page, 'gc-02-quantify-card.png');

    // The card equals the Python twin (the server's compute) to 1e-9, with the same defaults.
    const cells = JSON.parse((await card.getByTestId('graph-quant-cells').getAttribute('data-cells'))!) as Array<[string, string, number | null, number | null, number | null, number | null]>;
    const twin = await (await page.request.post(`${server.baseUrl}/api/graph/quantify`, { data: { ...base, feature: het.id, compute: true,
      options: { spanning: false }, measures: ['graph:opening', 'layer:fire', 'layer:nuc'], comparison: 'carriers-datasets' } })).json();
    expect(twin.result.cells.length).toBe(cells.length);
    for (const [m, g, v, lo, hi, n] of cells) {
      const t = twin.result.cells.find((c: any) => c.measure === m && c.group === g);
      expect(t, `${m} ${g}`).toBeTruthy();
      expect(t.n).toBe(n);
      for (const [a, b] of [[v, t.value], [lo, t.lo], [hi, t.hi]] as const) {
        if (a == null || b == null) expect(a).toBe(b); else expect(Math.abs(a - b)).toBeLessThanOrEqual(1e-9 * Math.max(1, Math.abs(b)));
      }
    }

    // The link back: a table row keeps only that cell's reads in the panels of its dataset.
    await card.getByTestId('quant-show-table').click();
    const liftedFire = cells.find(c => c[0] === 'layer:fire' && /livelift:carrier$/.test(c[1]))!;
    const hostKey0 = await s.get<string>(`s => { const p = s.panels.find(p => p.id === ${JSON.stringify(hostId)}); return p.stateKey ?? p.datasetId; }`);
    await card.locator(`[data-testid="quant-row"][data-measure="layer:fire"][data-group="${liftedFire[1]}"]`).click();
    await expect.poll(() => page.evaluate(k => (window as any).__FIBERBROWSER_STORE__.getState().filteredReadIds[k as string]?.size ?? 0, hostKey0)).toBe(liftedFire[5]);
    expect(await page.evaluate(k => (window as any).__FIBERBROWSER_STORE__.getState().readFilterSources[k as string]?.target, hostKey0)).toBe('graph-carriers');
    await card.locator(`[data-testid="quant-row"][data-measure="layer:fire"][data-group="${liftedFire[1]}"]`).click();
    await expect.poll(() => page.evaluate(k => (window as any).__FIBERBROWSER_STORE__.getState().readFilterSources[k as string]?.target ?? null, hostKey0)).toBeNull();
    await card.getByTestId('quant-show-bar').click();

    // From Python (BrowserClient.set_graph_quant → /api/jupyter/settings): applied in the page and read back.
    await page.request.post(`${server.baseUrl}/api/jupyter/settings`, { data: { graph_carriers: { op: 'settings', settings: { junction: 175 } } } });
    await expect.poll(() => s.get<number>('s => s.graphQuant.settings.junction'), { timeout: 60_000,
      message: `jupyter ${await s.get<string>('s => String(s.jupyterVersion)')}; page errors ${JSON.stringify(errors)}` }).toBe(175);
    await expect.poll(async () => (await (await page.request.get(`${server.baseUrl}/api/jupyter/settings`)).json()).settings?.graph_quant?.settings?.junction,
      { timeout: 60_000 }).toBe(175);
    await page.request.post(`${server.baseUrl}/api/jupyter/settings`, { data: { graph_carriers: { op: 'settings', settings: { junction: 150 } } } });
    await expect.poll(() => s.get<number>('s => s.graphQuant.settings.junction'), { timeout: 60_000 }).toBe(150);
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 300_000 });

    // The axis toggle: scaled interior ⇄ true bp, saved in the card's state.
    await expect(card.getByTestId('graph-quant-profile')).toHaveAttribute('data-axis', 'scaled');
    await card.getByTestId('graph-quant-axis-bp').click();
    await expect(card.getByTestId('graph-quant-profile')).toHaveAttribute('data-axis', 'bp', { timeout: 120_000 });
    expect(await s.get<string>('s => s.graphQuant.settings.axis')).toBe('bp');
    await card.evaluate(e => { e.scrollTop = e.scrollHeight; });
    await shot(page, 'gc-03-profile-true-bp.png');
    await card.evaluate(e => { e.scrollTop = 0; });
    await card.getByTestId('graph-quant-axis-scaled').click();
    await expect(card.getByTestId('graph-quant-profile')).toHaveAttribute('data-axis', 'scaled', { timeout: 120_000 });

    // The toolbar's spanning reads checkbox: on, reads must span the bound + 50 bp.
    const overlap = (await card.getByTestId('graph-quant-counts').textContent())!;
    await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setSpanningOnly(true));
    await expect(card.getByTestId('graph-quant-counts')).toContainText('spanning the bound + 50 bp', { timeout: 120_000 });
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
    expect((await card.getByTestId('graph-quant-counts').textContent())).not.toBe(overlap);
    await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setSpanningOnly(false));
    await expect(card.getByTestId('graph-quant-counts')).toContainText('overlapping the bound', { timeout: 120_000 });

    // Carriers › Select carriers: exactly the server's carriers, in the host (its haplotype) and its members.
    const status = await (await page.request.post(`${server.baseUrl}/api/graph/carriers`, { data: { ...base, feature: het.id, options: { spanning: false } } })).json();
    const liftedCarriers = new Set<string>(status.reads.filter((r: any) => r.status === 'carrier' && r.path.startsWith('mat')).map((r: any) => r.id));
    pt = await point();
    await page.mouse.click(pt.x, pt.y, { button: 'right' });
    await menu.getByText('Carriers', { exact: true }).click();
    await shot(page, 'gc-04-carriers-menu.png');
    await menu.getByText('Select carriers', { exact: true }).click();
    const hostKey = await s.get<string>(`s => { const p = s.panels.find(p => p.id === ${JSON.stringify(hostId)}); return p.stateKey ?? p.datasetId; }`);
    await expect.poll(() => page.evaluate(k => [...((window as any).__FIBERBROWSER_STORE__.getState().selectedReadIds[k as string] ?? [])].sort(), hostKey),
      { timeout: 180_000, message: await page.evaluate(() => { const st = (window as any).__FIBERBROWSER_STORE__.getState();
        return JSON.stringify({ panels: st.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => [p.id, p.stateKey, p.datasetId, p.liftHap, p.viewMode]),
          sel: Object.fromEntries(Object.entries(st.selectedReadIds).map(([k, v]: any) => [k, v.size])), err: document.querySelector('[data-testid="graph-site-sort-error"]')?.textContent ?? null }); }) })
      .toEqual([...liftedCarriers].sort());
    await expect.poll(() => page.evaluate(pid => (window as any).__FIBERBROWSER_GRAPH_SCENES__?.[pid as string]?.reads?.drawn?.outlined ?? 0, hostId)).toBeGreaterThan(0);
    await shot(page, 'gc-05-carriers-selected.png');

    // Keep only carriers, then clear (the carrier filter only).
    await card.getByTestId('graph-quant-action-filter').click();
    await expect.poll(() => page.evaluate(k => (window as any).__FIBERBROWSER_STORE__.getState().readFilterSources[k as string]?.target ?? null, hostKey), { timeout: 180_000 }).toBe('graph-carriers');
    await card.getByTestId('graph-quant-action-clear').click();
    await expect.poll(() => page.evaluate(k => (window as any).__FIBERBROWSER_STORE__.getState().readFilterSources[k as string]?.target ?? null, hostKey)).toBeNull();

    // Split by carrier: peer panels per dataset (carriers, non-carriers); the graph host stays shown.
    // (A dataset with a panel splits: the native dataset added through the API has none here, so it does not.)
    const nativePanels = await s.get<number>('s => s.panels.filter(p => p.contentType === "dataset" && p.datasetId && !p.datasetId.includes("livelift")).length');
    await card.getByTestId('graph-quant-action-split').click();
    await expect.poll(() => s.get<number>('s => s.panels.filter(p => p.readSubset && /insertion/.test(p.readSubset.label)).length'), { timeout: 180_000 })
      .toBe(2 + (nativePanels ? 2 : 0));
    expect(await s.get<boolean>(`s => !s.panels.find(p => p.id === ${JSON.stringify(hostId)}).collapsed`)).toBe(true);
    const liftedSplit = await s.get<string[]>('s => s.panels.filter(p => p.readSubset && p.liftHap).map(p => `${p.readSubset.rule.groupKeys[0]}:${p.liftHap}`).sort()');
    expect(liftedSplit).toEqual(['carrier:MAT', 'non-carrier:PAT']);
    await shot(page, 'gc-06-split-by-carrier.png');

    // The homozygous AluY: carriers only, with the note (nothing substituted).
    await page.evaluate(([pid, r, f]) => {
      const st = (window as any).__FIBERBROWSER_STORE__.getState();
      st.openGraphQuant({ panelId: pid, label: 'AluY', ref: { registrationId: r.id, revisions: r.revisions, target: 'grch38_chr3', contig: 'chr3', position: f.position, id: f.id, bp: f.bp } });
    }, [hostId, reg, hom] as const);
    await expect(card).toHaveAttribute('data-feature', hom.id, { timeout: 300_000 });
    await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 300_000 });
    await expect(card.getByTestId('graph-quant-note').first()).toContainText('No non-carriers are present');
    // Carriers only: no non-carrier group from any dataset (native reads ending inside the insertion are not judged).
    const homCells = JSON.parse((await card.getByTestId('graph-quant-cells').getAttribute('data-cells'))!) as Array<[string, string]>;
    expect(homCells.length).toBeGreaterThan(0);
    expect(homCells.filter(c => c[1].endsWith(':non-carrier'))).toEqual([]);
    await expect(card.getByTestId('quant-tests')).toHaveCount(0);   // no comparison: no test of equal shares
    const homGroups = await card.getByTestId('quant-row').count() + await card.getByTestId('quant-result').count();
    expect(homGroups).toBeGreaterThan(0);
    await shot(page, 'gc-07-homozygous-carriers-only.png');
    await card.getByTestId('graph-quant-close').click();
    await expect(card).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally {
    await stopServer(server);
  }
});
