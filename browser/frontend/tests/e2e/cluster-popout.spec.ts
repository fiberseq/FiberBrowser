/**
 * Cluster pop-outs as first-class datasets (3.2).
 *
 * Acceptance coverage (neutral tracked NAPA demo BAM only):
 * 1. Primary workflow: from one BAM, cluster → pop out two clusters separately via PopOutPicker →
 *    verify minimized source panel in the minimized bar AND minimizing a pop-out shows "pop-out of" →
 *    co-cluster TFs across the two pop-outs in ONE /api/cluster_all fit → verify two dataset groups in
 *    Plots and Quantify → verify zero parent-only reads appear anywhere → verify browser & Python
 *    BrowserClient membership digests and counts are byte-for-byte identical → verify session v2.1
 *    save/restore round-trip preserves pop-out datasets, digests, and minimized state.
 * 2. Linked two-dataset pop-out: WT + KO linked and co-clustered → popping cluster N creates
 *    "WT · Cluster N" and "KO · Cluster N" as separate datasets (never pooled).
 * 3. Follow vs Freeze & Outside fitted region: Follow grows on zoom-out via refill while keeping
 *    starting reads; Freeze keeps exact starting molecules; panning outside fitted region displays
 *    "Outside the fitted region · Go back" (never parent reads) and Go back returns to origin.
 *
 * Set FIBERBROWSER_POPOUT_SHOTS=<dir> to also capture clean screenshots on neutral demo data.
 */
import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect, panelButton, type ServerFixture } from './fixtures/server';
import type { Page } from '@playwright/test';

test.use({ fixtureBam: 'demo' });

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR
  ? path.resolve(process.env.FIBERBROWSER_TEST_DIR)
  : path.resolve(__dirname, '../../../..');
const PYTHON_BIN = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python3';
const SHOTS = process.env.FIBERBROWSER_POPOUT_SHOTS?.trim();

if (SHOTS) mkdirSync(SHOTS, { recursive: true });

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(0, { timeout: 3_000 }).catch(() => undefined);
  await page.waitForTimeout(350);
  await page.screenshot({ path: path.join(SHOTS, name) });
}

const getState = <T,>(page: Page, fn: (s: any) => T): Promise<T> =>
  page.evaluate((f: string) => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString());

async function openDemoAt(page: Page, server: ServerFixture, region: { chrom: string; start: number; end: number }) {
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    if (!sessionStorage.getItem('cluster-popout-init')) {
      localStorage.clear();
      sessionStorage.setItem('cluster-popout-init', '1');
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    }
  });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1680, height: 1050 });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), { timeout: 30_000 });
  await page.evaluate((r: typeof region) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    store.setState({
      spanningOnly: false,
      minFootprints: 5,
      minFootprintsAuto: false,
      readDisplayMode: 'all',
      allReadsDisplayCap: 400,
    });
    store.getState().setViewport(r.chrom, r.start, r.end);
  }, region);
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 30_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
}

async function openPopoutPickerFromToolbar(page: Page) {
  const btn = page.getByTestId('cluster-popout-button');
  if (!(await btn.isVisible())) {
    await page.getByTestId('toolbar-group-toggle-cluster').first().click();
  }
  await expect(btn).toBeVisible({ timeout: 10_000 });
  await btn.click();
  await expect(page.getByTestId('cluster-popout-dialog')).toBeVisible({ timeout: 10_000 });
}

test('primary workflow: pop out two clusters separately, co-cluster TFs in one fit, Plots + Quantify, Python parity, minimized bar, session round-trip', async ({ page, server }, info) => {
  test.setTimeout(300_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const region = server.defaultRegion!;
  await openDemoAt(page, server, region);

  const sourceInfo = await getState(page, s => {
    const ds = s.datasets[0];
    const panel = s.panels.find((p: any) => p.contentType === 'dataset' && p.datasetId === ds.id);
    return { datasetId: ds.id as string, label: ds.label as string, panelId: panel.id as string };
  });

  // 1. Cluster the single BAM into 3 accessibility clusters (full run, no preview cap so server & UI share exact fit).
  await page.evaluate((r: typeof region) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const rule = { ...(store.getState().peakRules[0] ?? { id: 'pop-acc', enabled: true, name: 'Accessibility', color: '#167dcd' }), id: 'pop-acc', enabled: true };
    const mid = Math.floor((r.start + r.end) / 2);
    store.setState({
      clusterPreparationCount: null,
      clusterMethod: 'kmeans',
      clusterK: 3,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0, 1]),
      peakRules: [rule],
      peaksByRule: {
        'pop-acc': [
          { start: mid - 600, end: mid - 100, index: 0, layer: 0 },
          { start: mid + 100, end: mid + 600, index: 1, layer: 0 },
        ],
      },
      peaksLocked: true,
    });
  }, region);

  const fitDone = page.waitForResponse(res => res.url().includes('/api/cluster_all') && res.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('cluster-run-button').click();
  expect((await fitDone).ok()).toBe(true);
  await expect.poll(
    () => getState(page, s => Object.keys(s.clusterAssignments[s.datasets[0].id] ?? {}).length),
    { timeout: 30_000 },
  ).toBeGreaterThan(50);

  const initialClusters = await getState(page, s => {
    const assigns = s.clusterAssignments[s.datasets[0].id] ?? {};
    const byCluster: Record<number, string[]> = {};
    for (const [rid, cid] of Object.entries(assigns)) {
      const n = Number(cid);
      if (n < 0) continue;
      (byCluster[n] ??= []).push(rid);
    }
    return Object.entries(byCluster)
      .map(([cid, ids]) => ({ cid: Number(cid), ids }))
      .sort((a, b) => b.ids.length - a.ids.length);
  });
  expect(initialClusters.length).toBeGreaterThanOrEqual(3);
  const [cA, cB, cParentOnly] = initialClusters;
  const parentOnlySet = new Set(cParentOnly.ids);

  // 2. Pop out two clusters (cA and cB) separately via PopOutPicker.
  await openPopoutPickerFromToolbar(page);
  await expect(page.getByTestId('popout-mode-follow')).toBeChecked();
  await expect(page.getByTestId('popout-include-refill')).toBeChecked();
  await expect(page.getByTestId('popout-minimize-source')).toBeChecked();

  // Ensure exactly cA and cB are checked.
  for (const cl of initialClusters) {
    const cb = page.getByTestId(`popout-cluster-checkbox-${cl.cid}`);
    const want = cl.cid === cA.cid || cl.cid === cB.cid;
    await cb.setChecked(want);
  }
  await page.getByTestId('popout-combine-separate').click();
  await expect(page.getByTestId('popout-preview')).toContainText(`Cluster ${cA.cid}`);
  await expect(page.getByTestId('popout-preview')).toContainText(`Cluster ${cB.cid}`);
  await shot(page, '1-picker-two-clusters.png');

  const popResp = page.waitForResponse(res => res.url().includes('/api/datasets/pop_out_clusters') && res.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await popResp).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0);

  // 3. Verify two new first-class pop-out datasets, hidden scratch paths, and minimized bar behavior.
  const popouts = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster')
      .map((d: any) => {
        const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === d.id);
        return { id: d.id as string, label: d.label as string, path: d.path as string, pool: d.read_pool, panelId: p?.id as string, popOutOf: p?.popOutOf };
      }),
  );
  expect(popouts).toHaveLength(2);
  for (const p of popouts) {
    expect(p.path).toBe('');
    expect(p.pool.mode).toBe('follow');
    expect(p.popOutOf).toBe(sourceInfo.datasetId);
  }
  const popA = popouts.find(p => p.pool.cluster_ids.includes(cA.cid))!;
  const popB = popouts.find(p => p.pool.cluster_ids.includes(cB.cid))!;
  expect(popA && popB).toBeTruthy();

  // Source panel is minimized and visible in the minimized bar.
  await expect(page.getByTestId('minimized-bar')).toBeVisible();
  await expect(page.getByTestId(`minimized-label-${sourceInfo.panelId}`)).toBeVisible();
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
  await shot(page, '2-popouts-with-minimized-source.png');

  // Minimizing a pop-out panel shows "pop-out of <source>" in the minimized bar; clicking restores it.
  await page.getByTestId(`panel-minimize-${popA.panelId}`).click();
  await expect(page.getByTestId(`minimized-popout-${popA.panelId}`)).toContainText(`pop-out of ${sourceInfo.label}`);
  await shot(page, '3-minimized-popout-of-label.png');
  await page.getByTestId(`minimized-label-${popA.panelId}`).click();
  await expect(page.getByTestId(`minimized-label-${popA.panelId}`)).toHaveCount(0);

  // Verify exact membership isolation in /api/datasets/{id}/read_pool and /api/reads/compact.
  const poolADetail = await (await page.request.get(`${server.baseUrl}/api/datasets/${popA.id}/read_pool?include_members=true`)).json();
  const poolBDetail = await (await page.request.get(`${server.baseUrl}/api/datasets/${popB.id}/read_pool?include_members=true`)).json();
  const membersA = new Set<string>(poolADetail.members);
  const membersB = new Set<string>(poolBDetail.members);
  expect(membersA.size).toBe(cA.ids.length);
  expect(membersB.size).toBe(cB.ids.length);
  for (const rid of parentOnlySet) {
    expect(membersA.has(rid)).toBe(false);
    expect(membersB.has(rid)).toBe(false);
  }
  for (const [pop, mem] of [[popA, membersA], [popB, membersB]] as const) {
    const cr = await (await page.request.get(
      `${server.baseUrl}/api/reads/compact?chrom=${region.chrom}&start=${region.start}&end=${region.end}&dataset_id=${pop.id}&spanning=false&min_footprints=5&max_reads=5000`,
    )).json();
    const seen = (cr.reads as Array<{ id: string }>).map(r => r.id);
    expect(seen.length).toBeGreaterThan(0);
    expect(seen.every(id => mem.has(id) && !parentOnlySet.has(id))).toBe(true);
  }

  // 4. Co-cluster TFs across the TWO pop-outs in ONE /api/cluster_all fit (source excluded!).
  await page.evaluate((r: typeof region) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const rule = { ...(store.getState().peakRules[0] ?? { id: 'pop-tf', enabled: true, name: 'TF', color: '#d97706' }), id: 'pop-tf', enabled: true };
    const mid = Math.floor((r.start + r.end) / 2);
    store.setState({
      clusterPreparationCount: null,
      clusterMethod: 'kmeans',
      clusterK: 2,
      clusterPeakMode: 'tf',
      selectedPeaks: new Set([0, 1]),
      peakRules: [rule],
      peaksByRule: {
        'pop-tf': [
          { start: mid - 400, end: mid - 200, index: 0, layer: 0 },
          { start: mid + 200, end: mid + 400, index: 1, layer: 0 },
        ],
      },
      peaksLocked: true,
    });
  }, region);

  let jointRequestDatasets: string[] | null = null;
  const tfReqPromise = page.waitForRequest(req => {
    if (!req.url().includes('/api/cluster_all') || req.method() !== 'POST') return false;
    const body = req.postDataJSON();
    jointRequestDatasets = (body.dataset_ids ?? []).slice().sort();
    return true;
  }, { timeout: 60_000 });
  const tfRespPromise = page.waitForResponse(res => res.url().includes('/api/cluster_all') && res.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('cluster-run-button').click();
  await tfReqPromise;
  const tfResp = await tfRespPromise;
  expect(tfResp.ok()).toBe(true);
  expect(jointRequestDatasets).toEqual([popA.id, popB.id].sort());
  const tfJson = await tfResp.json();
  const tfIdsA = Object.keys(tfJson.results[popA.id]?.assignments ?? {});
  const tfIdsB = Object.keys(tfJson.results[popB.id]?.assignments ?? {});
  expect(tfIdsA.length).toBeGreaterThan(0);
  expect(tfIdsB.length).toBeGreaterThan(0);
  expect(tfIdsA.every(id => membersA.has(id) && !parentOnlySet.has(id))).toBe(true);
  expect(tfIdsB.every(id => membersB.has(id) && !parentOnlySet.has(id))).toBe(true);
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
  await shot(page, '4-coclustered-tfs-two-popouts.png');

  // 5. Plots shows TWO dataset groups (Compare A - B enabled!).
  await page.keyboard.press('p');
  const ws = page.getByTestId('plots-workspace');
  await expect(ws).toBeVisible({ timeout: 20_000 });
  await ws.getByTestId('plots-type-size-enrichment').click();
  await ws.getByTestId('plots-source-all_footprints').click();
  await ws.getByTestId('plots-group-dataset').click();
  const plot = ws.getByTestId('plots-size-plot');
  await expect(plot).toHaveAttribute('data-state', 'current', { timeout: 90_000 });
  await expect(plot.getByTestId('plots-size-panel')).toHaveCount(2);
  await expect(ws.getByTestId('plots-compare-diff')).toBeEnabled();
  await shot(page, '5-plots-two-dataset-groups.png');
  await page.getByTestId('workspace-browser').click();
  await expect(ws).toBeHidden({ timeout: 15_000 });

  // 6. Quantify shows TWO dataset groups (UI card + server /api/meta_locus/quantify, zero parent-only reads).
  await panelButton(page, 'quantify-window').first().click();
  const quantHost = page.getByTestId('quant-host-card');
  await expect(quantHost).toBeVisible({ timeout: 20_000 });
  await quantHost.getByTestId('quant-comparison').selectOption('datasets');
  await expect(quantHost).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  await expect(quantHost).toContainText(popA.label);
  await expect(quantHost).toContainText(popB.label);
  await shot(page, '6-quantify-two-dataset-groups.png');
  await page.getByTestId('analysis-panel-header-quantify-window').getByRole('button', { name: 'Close panel' }).click();
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow(null));

  // Verify backend /api/meta_locus/quantify returns the exact two pop-out dataset groups and zero parent-only reads.
  const qRes = await page.request.post(`${server.baseUrl}/api/meta_locus/quantify?min_footprints=5`, {
    data: {
      region: `${region.chrom}:${region.start}-${region.end}`,
      dataset_ids: [popA.id, popB.id],
      window_genomic: [region.start, region.end],
      min_footprints: 5,
      spec: { comparison: 'datasets', measures: ['layer:tf', 'layer:nuc'], readSource: 'fetch' },
    },
  });
  expect(qRes.ok()).toBe(true);
  const quantData = await qRes.json();
  const qGroups: Array<{ id: string }> = quantData.result?.groups ?? [];
  expect(qGroups.map(g => g.id).sort()).toEqual([`ds:${popA.id}`, `ds:${popB.id}`].sort());
  const qUsed = Object.values(quantData.sampled ?? {}).map((v: any) => Number(v.used)).sort((a, b) => a - b);
  expect(qUsed).toEqual([popA.pool.count, popB.pool.count].sort((a, b) => a - b));

  // 7. Browser ↔ Python parity on the exact same live server & clustering fit.
  const pyScript = `
import json, sys
sys.path.insert(0, ${JSON.stringify(REPO_ROOT)})
from browser_client import BrowserClient
c = BrowserClient(${JSON.stringify(server.baseUrl)})
pools = c.pop_out_clusters(
    cluster_ids=[${cA.cid}, ${cB.cid}],
    source_dataset=${JSON.stringify(sourceInfo.datasetId)},
    combine="separate",
    mode="follow",
    membership="current",
    chrom=${JSON.stringify(region.chrom)},
    start=${region.start},
    end=${region.end},
    sync_ui=False,
)
out = [{"cluster_ids": p["read_pool"]["cluster_ids"], "count": p["count"], "digest": p["membership_digest"], "id": p["dataset_id"]} for p in pools]
for p in pools:
    c.remove_dataset(p["dataset_id"])
print(json.dumps(out))
`;
  const pyOut = execFileSync(PYTHON_BIN, ['-c', pyScript], {
    cwd: REPO_ROOT,
    encoding: 'utf8',
    timeout: 60_000,
    env: { ...process.env, PYTHONPATH: [REPO_ROOT, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter) },
  });
  const pyPools = JSON.parse(pyOut.trim()) as Array<{ cluster_ids: number[]; count: number; digest: string }>;
  const pyA = pyPools.find(p => p.cluster_ids.includes(cA.cid))!;
  const pyB = pyPools.find(p => p.cluster_ids.includes(cB.cid))!;
  expect(pyA.digest).toBe(popA.pool.membership_digest);
  expect(pyA.count).toBe(popA.pool.count);
  expect(pyB.digest).toBe(popB.pool.membership_digest);
  expect(pyB.count).toBe(popB.pool.count);

  // 8. Session v2.1 save / restore round-trip preserves pop-outs, digests, counts, and minimized source.
  const downloadPromise = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const sessionPath = info.outputPath('cluster-popout-session.json');
  await (await downloadPromise).saveAs(sessionPath);
  const savedJson = JSON.parse(readFileSync(sessionPath, 'utf8'));
  expect(savedJson.version).toBe('2.1');
  expect(Object.keys(savedJson.read_pools ?? {}).length).toBeGreaterThanOrEqual(2);
  for (const d of savedJson.datasets.filter((x: any) => x.read_pool)) {
    expect(d.paths ?? []).toEqual([]);
  }

  await page.reload();
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), { timeout: 30_000 });
  await page.route(/\/api\/pick_file(?:\?|$)/, route => route.fulfill({ json: { success: true, path: sessionPath, paths: [sessionPath] } }));
  const [imported] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST', { timeout: 60_000 }),
    page.getByTestId('load-file-button').click(),
  ]);
  expect(imported.ok()).toBe(true);

  await expect.poll(
    () => getState(page, s => s.datasets.filter((d: any) => d.read_pool?.kind === 'cluster').length),
    { timeout: 30_000 },
  ).toBe(2);
  const restored = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster')
      .map((d: any) => ({ cluster_ids: d.read_pool.cluster_ids as number[], count: d.read_pool.count as number, digest: d.read_pool.membership_digest as string })),
  );
  const rA = restored.find(r => r.cluster_ids.includes(cA.cid))!;
  const rB = restored.find(r => r.cluster_ids.includes(cB.cid))!;
  expect(rA.digest).toBe(popA.pool.membership_digest);
  expect(rA.count).toBe(popA.pool.count);
  expect(rB.digest).toBe(popB.pool.membership_digest);
  expect(rB.count).toBe(popB.pool.count);
  await expect(page.getByTestId('minimized-bar')).toBeVisible();
  expect(errors).toEqual([]);
});

test('linked two-dataset pop-out creates WT · Cluster N and KO · Cluster N separately (never pooled)', async ({ page, server }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const region = server.defaultRegion!;

  // Add a second dataset ("KO") and rename the first dataset to "WT".
  const addKo = await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: server.bamPath, label: 'KO' } });
  expect(addKo.ok()).toBe(true);
  await openDemoAt(page, server, region);
  await expect.poll(() => getState(page, s => s.datasets.length), { timeout: 20_000 }).toBe(2);

  const panelIds = await page.evaluate((r: typeof region) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    const datasets = st.datasets.map((d: any, i: number) => (i === 0 ? { ...d, label: 'WT' } : { ...d, label: 'KO' }));
    const panels = st.panels.map((p: any) => (p.contentType === 'dataset' ? { ...p, linkGroup: 'linked-wt-ko' } : p));
    const dsPanels = panels.filter((p: any) => p.contentType === 'dataset');
    const rule = { ...(st.peakRules[0] ?? { id: 'lnk-acc', enabled: true, name: 'Acc', color: '#167dcd' }), id: 'lnk-acc', enabled: true };
    const mid = Math.floor((r.start + r.end) / 2);
    store.setState({
      datasets,
      panels,
      selectedDatasets: new Set(dsPanels.map((p: any) => p.id)),
      clusterPreparationCount: null,
      clusterMethod: 'kmeans',
      clusterK: 3,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0]),
      peakRules: [rule],
      peaksByRule: { 'lnk-acc': [{ start: mid - 400, end: mid + 400, index: 0, layer: 0 }] },
      peaksLocked: true,
    });
    return { wtPanelId: dsPanels[0].id as string, koPanelId: dsPanels[1].id as string, wtId: datasets[0].id as string, koId: datasets[1].id as string };
  }, region);

  const fitDone = page.waitForResponse(res => res.url().includes('/api/cluster_all') && res.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('cluster-run-button').click();
  expect((await fitDone).ok()).toBe(true);
  await expect.poll(
    () => getState(page, s => Object.keys(s.clusterAssignments[s.datasets[0].id] ?? {}).length > 0 && Object.keys(s.clusterAssignments[s.datasets[1].id] ?? {}).length > 0),
    { timeout: 30_000 },
  ).toBe(true);

  await openPopoutPickerFromToolbar(page);
  await expect(page.getByTestId('popout-linked-note')).toContainText('WT, KO');
  await expect(page.getByTestId('popout-preview')).toContainText('WT · Cluster 0');
  await expect(page.getByTestId('popout-preview')).toContainText('KO · Cluster 0');

  const popResp = page.waitForResponse(res => res.url().includes('/api/datasets/pop_out_clusters') && res.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await popResp).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });

  const created = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster')
      .map((d: any) => ({ label: d.label as string, src: d.read_pool.source_dataset_id as string, count: d.read_pool.count as number })),
  );
  expect(created.map(c => c.label).sort()).toEqual(['KO · Cluster 0', 'WT · Cluster 0']);
  expect(created.find(c => c.label === 'WT · Cluster 0')?.src).toBe(panelIds.wtId);
  expect(created.find(c => c.label === 'KO · Cluster 0')?.src).toBe(panelIds.koId);
  await expect(page.getByTestId(`minimized-label-${panelIds.wtPanelId}`)).toBeVisible();
  await expect(page.getByTestId(`minimized-label-${panelIds.koPanelId}`)).toBeVisible();
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
  await shot(page, '7-linked-wt-ko-popout.png');
  expect(errors).toEqual([]);
});

test('Follow mode grows on zoom-out via refill; Freeze does not; outside fitted region shows banner and Go back', async ({ page, server }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const narrowOrigin = { chrom: 'chr19', start: 47_514_500, end: 47_515_600 };
  const wideRegion = { chrom: 'chr19', start: 47_514_000, end: 47_518_000 };
  const awayRegion = { chrom: 'chr19', start: 47_600_000, end: 47_604_000 };

  await openDemoAt(page, server, narrowOrigin);

  // Real sampled full fit (150 reads via analysisSampleCount / analysis_read_cap_v1) on narrow origin.
  // Popping out fit-only starts Follow and Freeze with the exact sampled fit members (< 150 reads);
  // zooming out to wideRegion then lets Follow refill take in all matching reads while Freeze keeps exact starting molecules.
  await page.evaluate(() => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const rule = { ...(store.getState().peakRules[0] ?? { id: 'fol-acc', enabled: true, name: 'Acc', color: '#167dcd' }), id: 'fol-acc', enabled: true };
    store.setState({
      clusterPreparationCount: null,
      analysisSampleCount: 150,
      clusterMethod: 'kmeans',
      clusterK: 2,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0]),
      peakRules: [rule],
      peaksByRule: { 'fol-acc': [{ start: 47_514_800, end: 47_515_400, index: 0, layer: 0 }] },
      peaksLocked: true,
    });
  });

  const fullFitResp = page.waitForResponse(
    res => {
      if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return false;
      try {
        const body = res.request().postDataJSON();
        return !body?.is_preview;
      } catch {
        return true;
      }
    },
    { timeout: 60_000 },
  );
  await page.getByTestId('cluster-run-button').click();
  expect((await fullFitResp).ok()).toBe(true);
  await expect.poll(
    () => getState(page, s => {
      const dsId = s.datasets[0]?.id;
      const sample = s.clusterPreparationSamples?.[dsId];
      const n = Object.keys(s.clusterAssignments?.[dsId] ?? {}).length;
      return Boolean(sample && sample.method !== 'displayed_reads_v1' && n > 0 && n <= 150);
    }),
    { timeout: 30_000 },
  ).toBe(true);

  // Pop out Cluster 0 in FOLLOW mode (fit-only starting membership; keep source open for Freeze comparison).
  await openPopoutPickerFromToolbar(page);
  await page.getByTestId('popout-mode-follow').click();
  await page.getByTestId('popout-include-refill').uncheck();
  await page.getByTestId('popout-minimize-source').uncheck();
  const followPop = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters'), { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await followPop).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });

  // Select source panel again and pop out Cluster 0 in FREEZE mode (fit-only starting membership; minimizing source).
  const srcPanelId = await getState(page, s => s.panels.find((p: any) => p.contentType === 'dataset' && p.datasetId === s.datasets[0].id).id as string);
  await page.evaluate((pid: string) => {
    (window as any).__FIBERBROWSER_STORE__.setState({ selectedDatasets: new Set([pid]) });
  }, srcPanelId);
  await openPopoutPickerFromToolbar(page);
  await page.getByTestId('popout-mode-freeze').click();
  await page.getByTestId('popout-include-refill').uncheck();
  await page.getByTestId('popout-minimize-source').check();
  const freezePop = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters'), { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await freezePop).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });
  await expect.poll(
    () => getState(page, s => Boolean(
      s.datasets.find((d: any) => d.read_pool?.mode === 'follow')
      && s.datasets.find((d: any) => d.read_pool?.mode === 'freeze'),
    )),
    { timeout: 15_000 },
  ).toBe(true);

  const before = await getState(page, s => {
    const f = s.datasets.find((d: any) => d.read_pool?.mode === 'follow');
    const z = s.datasets.find((d: any) => d.read_pool?.mode === 'freeze');
    return {
      followId: f.id as string,
      followCount: f.read_pool.count as number,
      followDigest: f.read_pool.membership_digest as string,
      freezeId: z.id as string,
      freezeCount: z.read_pool.count as number,
      freezeDigest: z.read_pool.membership_digest as string,
    };
  });
  expect(before.followCount).toBe(before.freezeCount);
  expect(before.followCount).toBeGreaterThan(0);
  expect(before.followCount).toBeLessThan(150);

  // Capture starting members of Follow dataset so we assert 100% retention after zoom-out.
  const startFollowMembers = new Set<string>(
    (await (await page.request.get(`${server.baseUrl}/api/datasets/${before.followId}/read_pool?include_members=true`)).json()).members,
  );

  // Zoom out to wideRegion (overlaps fitted region): Follow refreshes via refill and grows; Freeze stays exact!
  const refreshDone = page.waitForResponse(
    res => res.url().includes(`/api/datasets/${before.followId}/read_pool/refresh`) && res.request().method() === 'POST',
    { timeout: 60_000 },
  );
  await page.evaluate((r: typeof wideRegion) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, wideRegion);
  expect((await refreshDone).ok()).toBe(true);

  await expect.poll(
    () => page.evaluate((id: string) => (window as any).__FIBERBROWSER_STORE__.getState().datasets.find((d: any) => d.id === id)?.read_pool?.count ?? 0, before.followId),
    { timeout: 30_000 },
  ).toBeGreaterThan(before.followCount);

  const afterZoom = await page.evaluate(({ followId, freezeId }: { followId: string; freezeId: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const f = s.datasets.find((d: any) => d.id === followId);
    const z = s.datasets.find((d: any) => d.id === freezeId);
    return {
      followCount: f.read_pool.count as number,
      followGen: f.read_pool.generation as number,
      freezeCount: z.read_pool.count as number,
      freezeGen: z.read_pool.generation as number,
      freezeDigest: z.read_pool.membership_digest as string,
    };
  }, { followId: before.followId, freezeId: before.freezeId });
  expect(afterZoom.followCount).toBeGreaterThan(before.followCount);
  expect(afterZoom.followGen).toBeGreaterThanOrEqual(2);
  // Freeze did NOT grow or change digest!
  expect(afterZoom.freezeCount).toBe(before.freezeCount);
  expect(afterZoom.freezeGen).toBe(1);
  expect(afterZoom.freezeDigest).toBe(before.freezeDigest);

  // Follow retained every starting read.
  const afterFollowMembers = new Set<string>(
    (await (await page.request.get(`${server.baseUrl}/api/datasets/${before.followId}/read_pool?include_members=true`)).json()).members,
  );
  for (const rid of startFollowMembers) {
    expect(afterFollowMembers.has(rid)).toBe(true);
  }

  // Pan outside the fitted region: show "Outside the fitted region · Go back" banner, never parent reads!
  await page.evaluate((r: typeof awayRegion) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, awayRegion);
  await expect(page.getByTestId('popout-away-banner').first()).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('popout-away-text').first()).toContainText('Outside the fitted region');
  await shot(page, '8-outside-fitted-region-banner.png');

  // Zero parent reads returned at awayRegion for Follow pop-out.
  const awayCompact = await (await page.request.get(
    `${server.baseUrl}/api/reads/compact?chrom=${awayRegion.chrom}&start=${awayRegion.start}&end=${awayRegion.end}&dataset_id=${before.followId}&spanning=false&min_footprints=5`,
  )).json();
  expect(awayCompact.reads).toEqual([]);

  // Clicking "Go back" navigates back to the pop-out's origin!
  await page.getByTestId('popout-away-go-back').first().click();
  await expect.poll(() => getState(page, s => [s.start, s.end]), { timeout: 15_000 }).toEqual([narrowOrigin.start, narrowOrigin.end]);
  expect(errors).toEqual([]);
});

test('startup auto-jumps to reads after load and defers heartbeat dataset adoption while initial /api/status is in flight', async ({ page, server }) => {
  test.setTimeout(120_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const region = server.defaultRegion!;

  // Track any read fetches sent for the default empty locus (chr2L) before initial_position settles.
  const wrongChromReadRequests: string[] = [];
  page.on('request', req => {
    const url = req.url();
    if (url.includes('/api/reads/compact') && url.includes('chrom=chr2L')) {
      wrongChromReadRequests.push(url);
    }
  });

  // Delay the first initial_position /api/status response long enough for two tab heartbeats to complete.
  let delayedFirstStatus = false;
  let releaseStatus!: () => void;
  const statusGate = new Promise<void>(resolve => { releaseStatus = resolve; });
  let statusInFlight!: () => void;
  const statusSeen = new Promise<void>(resolve => { statusInFlight = resolve; });
  await page.route(/\/api\/status(?:\?|$)/, async route => {
    const url = route.request().url();
    if (!delayedFirstStatus && !url.includes('initial_position=false')) {
      delayedFirstStatus = true;
      statusInFlight();
      await statusGate;
    }
    await route.continue();
  });

  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.setViewportSize({ width: 1600, height: 1000 });
  const hb1 = page.waitForResponse(r => r.url().includes('/api/tabs/heartbeat') && r.request().method() === 'POST', { timeout: 15_000 });
  const navPromise = page.goto(server.baseUrl);
  await statusSeen;
  await hb1;

  // Wait past the 3 s launch-decision deciding window so ONLY the startup hydration guard suppresses adoption,
  // then trigger visibilitychange to fire heartbeat #2 (steady >= 2) while /api/status is still gated.
  await expect.poll(() => page.evaluate(() => Boolean((window as any).__FIBERBROWSER_STORE__)), { timeout: 15_000 }).toBe(true);
  await page.waitForTimeout(3_300);
  const hb2 = page.waitForResponse(r => r.url().includes('/api/tabs/heartbeat') && r.request().method() === 'POST', { timeout: 10_000 });
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await hb2;
  await page.waitForTimeout(300);

  // Heartbeat adoption must NOT mount datasets prematurely on empty chr2L while startup hydration is waiting on /api/status.
  const datasetsDuringHydration = await getState(page, s => s.datasets.length);
  expect(datasetsDuringHydration).toBe(0);
  expect(wrongChromReadRequests).toEqual([]);

  // Release /api/status: page hydrates datasets AND auto-jumps directly to reads on chr19.
  releaseStatus();
  await navPromise;
  await expect.poll(() => getState(page, s => s.chrom), { timeout: 30_000 }).toBe(region.chrom);
  await expect.poll(() => getState(page, s => s.datasets.length), { timeout: 30_000 }).toBeGreaterThan(0);
  await expect.poll(
    () => page.locator('[data-read-track-render-count]').first().getAttribute('data-read-track-render-count').then(v => Number(v ?? 0)),
    { timeout: 30_000 },
  ).toBeGreaterThan(0);
  expect(wrongChromReadRequests).toEqual([]);
  expect(errors).toEqual([]);
});
