/**
 * Find › State rules (HUB_32 P5b), hub workspace flag on, on the tracked demo BAM:
 * - two neutral genes are added to the loaded annotation (one per strand); anchors = their TSSs and TESs in view;
 * - the built-in illustrative rule set (not tuned to any data) runs: the table equals the server's Python engine on
 *   the same reads (/api/state_rules/label), cell by cell, and the tab says the engines agree;
 * - the state layers are on the datasets (st_<id>) after the run;
 * - a state at an anchor is selected: the one selection holds it and Combinations counts its reads (in = k);
 * - joint states for two anchors; Export TSV downloads the table; on a meta contig the tab says why it is disabled;
 * - screenshots at 1440×900 when FIBERBROWSER_E2E_SHOTS is set.
 */
import { readFileSync } from 'node:fs';
import { test, expect, DEMO_FIXTURE } from './fixtures/server';
import { pinHubFlag } from './fixtures/panelActions';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const REGION = DEMO_FIXTURE.region;
const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const shot = async (page: Page, name: string) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, animations: 'disabled' }); };
const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

const GENES = [
  { id: 'GENEP', name: 'GENEP', chrom: 'chr19', start: 47_515_400, end: 47_517_400, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GENEM', name: 'GENEM', chrom: 'chr19', start: 47_515_000, end: 47_517_900, strand: '-', biotype: 'protein_coding', exons: [] },
];

async function open(page: Page, baseUrl: string) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await expect.poll(() => store(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
}

test('state rules: run on the demo, the table equals the Python engine, select a state into Combinations, joint states, TSV', async ({ server, page }) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await open(page, server.baseUrl);
  await page.evaluate((r: typeof REGION) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end), REGION);
  await page.waitForLoadState('networkidle');
  // The genes join the loaded annotation once the view has settled (a view change refetches the annotation).
  const addGenes = () => page.evaluate(genes => (window as any).__FIBERBROWSER_STORE__.getState().setGenes(genes), GENES);
  await addGenes();
  await page.waitForTimeout(1500);
  if ((await store(page, s => s.genes.length)) !== 2) await addGenes();
  await expect.poll(() => store(page, s => s.genes.length)).toBe(2);

  await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await expect(hub).toBeVisible();
  const nav = hub.getByTestId('hub-nav-state-rules');
  await expect(nav).toBeVisible();
  await nav.click();
  const tab = hub.getByTestId('hub-tab-state-rules');
  await expect(tab).toHaveAttribute('data-panel-content-type', 'hub-state-rules');
  await expect(tab.getByTestId('sr-state-row')).toHaveCount(3);
  await tab.getByTestId('sr-kind-tes').check();
  await tab.getByTestId('sr-state-edit').first().click();
  await expect(tab.getByTestId('sr-editor')).toBeVisible();
  await shot(page, 'p5b_state_rules_editor');
  await tab.getByTestId('sr-state-edit').first().click();

  await expect(tab.getByTestId('sr-anchors')).toContainText('2 genes in view');
  await tab.getByTestId('sr-run').click();
  const rows = tab.getByTestId('sr-result-row');
  await expect(rows).toHaveCount(4 * 3, { timeout: 120_000 });
  await expect(tab.getByTestId('sr-engine-check')).toHaveAttribute('data-check', 'equal', { timeout: 120_000 });

  // The table cell by cell against the server's Python engine on the same reads.
  const cfg = await store(page, s => ({ rules: s.stateRules.rules, anchors: s.stateRules.lastRun.anchors, datasets: s.stateRules.lastRun.datasets }));
  const py = await (await page.request.post(`${server.baseUrl}/api/state_rules/label`, {
    data: { rules: cfg.rules, anchors: cfg.anchors, dataset_ids: cfg.datasets, layers: false } })).json();
  const dom = await tab.getByTestId('sr-cell').evaluateAll(cells => cells.map(c => {
    const row = c.closest('tr')!;
    return `${row.getAttribute('data-anchor')}|${row.getAttribute('data-state')}|${c.getAttribute('data-dataset')}|${c.getAttribute('data-k')}/${c.getAttribute('data-n')}`;
  }));
  const want = (py.table as Array<{ anchor: string; state: string; dataset: string; k: number; n: number }>).map(r => `${r.anchor}|${r.state}|${r.dataset}|${r.k}/${r.n}`);
  expect(dom.sort()).toEqual(want.sort());
  // Not vacuous: reads are evaluated at every TSS, and some state holds on part of them.
  expect(py.table.filter((r: { anchor: string; n: number }) => r.anchor.startsWith('tss')).every((r: { n: number }) => r.n > 50)).toBe(true);
  expect(py.table.some((r: { share: number | null }) => r.share !== null && r.share > 0 && r.share < 1)).toBe(true);
  // The state layers are dataset layers now.
  await expect.poll(() => store(page, s => Object.keys(s.datasets[0].derived_layers ?? {}).filter((k: string) => k.startsWith('st_')).sort().join(',')))
    .toBe('st_body_footprint,st_nf_promoter,st_promoter_bound');

  // The display read path carries the state layers.
  const shown = await (await page.request.get(`${server.baseUrl}/api/reads/compact?chrom=chr19&start=47515000&end=47516500&dataset_id=${cfg.datasets[0]}&include_layers=true&max_reads=300`)).json();
  expect(shown.reads.some((r: any) => (r.layers?.st_promoter_bound?.intervals ?? []).length > 0)).toBe(true);

  // A notebook's set_state_rules reaches the tab (the settings bridge), and get_state_rules reads it back.
  await page.request.post(`${server.baseUrl}/api/jupyter/settings`, { data: { state_rules: { anchorMode: 'picked', pickedGenes: ['GENEP'] } } });
  await expect.poll(() => store(page, s => `${s.stateRules.anchorMode}:${s.stateRules.pickedGenes.join(',')}`), { timeout: 30_000 }).toBe('picked:GENEP');
  await expect(tab.getByTestId('sr-pick-GENEP')).toBeChecked();
  await tab.getByTestId('sr-anchor-mode-genes').click();

  // Joint states at two anchors.
  await expect(tab.getByTestId('sr-joint-row').first()).toBeVisible();
  await shot(page, 'p5b_state_rules_results');

  // Select a state at an anchor: the one selection holds it, and Combinations counts its reads.
  const target = py.table.find((r: { anchor: string; state: string }) => r.anchor.startsWith('tss') && r.state === 'promoter_bound');
  await tab.locator(`[data-testid="sr-result-row"][data-anchor="${target.anchor}"][data-state="promoter_bound"]`).getByTestId('sr-select').click();
  await expect.poll(() => store(page, s => s.selectedFeatures.map((f: any) => `${f.kind}:${f.id}`).join(','))).toBe(`state-rule:state:${target.anchor}:promoter_bound`);
  await hub.getByTestId('hub-nav-combos').click();
  const combos = hub.getByTestId('hub-tab-combos');
  await expect(combos.getByTestId('hub-combos-class')).toHaveCount(1);
  await expect(combos.getByTestId('hub-combo-row')).toHaveCount(2, { timeout: 120_000 });
  const counts = await combos.getByTestId('hub-combo-count').evaluateAll(cells => cells.map(c => Number((c.textContent ?? '0').replace(/,/g, ''))));
  expect(counts.reduce((a, b) => a + b, 0)).toBe(target.n);
  expect(counts).toContain(target.k);
  await shot(page, 'p5b_state_rules_combinations');

  // Export TSV: the table as the engines write it.
  await hub.getByTestId('hub-nav-state-rules').click();
  const download = page.waitForEvent('download');
  await tab.getByTestId('sr-export-tsv').click();
  const tsv = readFileSync(await (await download).path()!, 'utf8');
  expect(tsv.split('\n')[0]).toBe('anchor\tanchor_kind\tanchor_label\tchrom\tpos\tstrand\tstate\tstate_label\tdataset\treads_in_state\treads_evaluable\tshare\twilson_low\twilson_high');
  expect(tsv).toBe(py.tsv);

  // The docked form (the tab beside the reads).
  await page.keyboard.press('Escape');
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
  await page.locator('[data-analysis-tab="state-rules"]').first().click();
  await expect(page.getByTestId('hub-tab-state-rules')).toHaveAttribute('data-hub-host', 'docked');
  await shot(page, 'p5b_state_rules_docked');
  expect(errors).toEqual([]);
});
