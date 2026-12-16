/**
 * One cluster order in every open sample (user report against 3.1.3: "the clusters are not staying in a consistent
 * sort order between multiple open samples"). Two samples (the demo BAM opened twice, so a read's cluster must be the
 * same in both), clustered together, then sorted with a different read subset shown in one sample, unlinked, dragged,
 * split into a third panel, re-clustered and undone: every panel draws the clusters it holds in the same order, with
 * the same numbers (labels) and colours. The per-panel order stays available as a parameter.
 */
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';

const state = <T,>(page: Page, fn: (s: any, store: any) => T) => page.evaluate(f => {
  const store = (window as any).__FIBERBROWSER_STORE__;
  return new Function('s', 'store', `return (${f})(s, store)`)(store.getState(), store);
}, fn.toString()) as Promise<T>;

// The order-scope toggle sits in the Sort group's options, which the toolbar folds when the row is short of room.
async function orderScopeToggle(page: Page) {
  const toggle = page.getByTestId('sort-cluster-order-scope');
  if (!(await toggle.isVisible().catch(() => false))) {
    const open = page.getByTestId('toolbar-group-toggle-sort').first();
    if (await open.isVisible().catch(() => false)) await open.click();
    else {
      await page.getByTestId('toolbar-groups-more').click();
      await page.getByTestId('toolbar-groups-more-menu').getByTestId('toolbar-group-toggle-sort').click();
    }
  }
  await expect(toggle).toBeVisible();
  return toggle;
}

async function settled(page: Page) {
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 90_000 }).toBe(0);
  await page.waitForTimeout(400);
}
async function idle(page: Page, button: string) {
  await expect(page.getByTestId(button)).not.toHaveAttribute('aria-busy', 'true', { timeout: 90_000 });
  await expect(page.getByTestId('analysis-progress').getByRole('button', { name: 'Stop refinement' })).toHaveCount(0, { timeout: 90_000 });
  await page.waitForTimeout(400);
  await settled(page);
}

/** Per panel: the cluster sequence its displayed reads are drawn in (activeReadIds, top to bottom). */
const drawn = (page: Page) => state(page, s => {
  const out: Record<string, number[]> = {};
  for (const p of s.panels.filter((p: any) => p.contentType === 'dataset')) {
    const k = p.stateKey ?? p.datasetId;
    const a = s.clusterAssignments[k] ?? {};
    const seq: number[] = [];
    for (const id of s.activeReadIds[k] ?? []) {
      const c = a[id];
      if (c === undefined) continue;
      if (seq[seq.length - 1] !== c) seq.push(c);
    }
    out[k] = seq;
  }
  return out;
});

/**
 * Every panel draws clusters, each in one block, and one order holds every panel's sequence (the clusters two panels
 * share in the same order, and no cycle over three or more: A 0,1 / B 1,2 / C 2,0 agree pairwise but not as one).
 */
function expectOneOrder(seqs: Record<string, number[]>, what: string) {
  const keys = Object.keys(seqs);
  expect(keys.length, what).toBeGreaterThanOrEqual(2);
  for (const k of keys) expect(seqs[k].length, `${what}: ${k} draws clustered reads`).toBeGreaterThan(0);
  for (const k of keys) expect(new Set(seqs[k]).size, `${what}: ${k} draws each cluster in one block`).toBe(seqs[k].length);
  const next = new Map<number, Set<number>>();
  for (const seq of Object.values(seqs)) for (let i = 1; i < seq.length; i++) {
    next.set(seq[i - 1], (next.get(seq[i - 1]) ?? new Set()).add(seq[i]));
  }
  const state = new Map<number, number>();
  const cyclic = (c: number): boolean => {
    if (state.get(c) === 1) return true;
    if (state.get(c) === 2) return false;
    state.set(c, 1);
    for (const d of next.get(c) ?? []) if (cyclic(d)) return true;
    state.set(c, 2);
    return false;
  };
  expect([...next.keys()].some(cyclic), `${what}: one order holds every panel's`).toBe(false);
  for (const a of keys) for (const b of keys) {
    const common = seqs[a].filter(c => seqs[b].includes(c));
    expect(seqs[b].filter(c => common.includes(c)), `${what}: ${a} vs ${b}`).toEqual(common);
  }
}

/** The colours of the cluster strip down each read canvas's sidebar (runs, top to bottom). */
const stripColours = (page: Page) => page.evaluate(() => {
  const out: Record<string, string[]> = {};
  for (const el of Array.from(document.querySelectorAll('[data-read-track-state-key]'))) {
    const canvas = el.querySelector('canvas') as HTMLCanvasElement | null;
    const key = el.getAttribute('data-read-track-state-key')!;
    if (!canvas) continue;
    const ctx = canvas.getContext('2d');
    if (!ctx) continue;
    const x = Math.max(1, Math.round(2 * (canvas.width / Math.max(1, canvas.clientWidth))));
    const top = Math.round(canvas.height * 0.2);
    const col = ctx.getImageData(x, top, 1, Math.round(canvas.height * 0.75)).data;
    const runs: string[] = [];
    for (let i = 0; i < col.length; i += 4) {
      if (col[i + 3] === 0 || (col[i] > 250 && col[i + 1] > 250 && col[i + 2] > 250)) continue;
      const c = `${col[i]},${col[i + 1]},${col[i + 2]}`;
      if (runs[runs.length - 1] !== c) runs.push(c);
    }
    out[key] = runs;
  }
  return out;
});

test('every open sample draws its clusters in one shared order, with the same numbers and colours', async ({ page, server }, info) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const added = await page.request.post(`${server.baseUrl}/api/datasets/add`, { data: { path: server.bamPath, label: 'Sample B' } });
  expect(added.ok()).toBe(true);
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    localStorage.clear(); sessionStorage.clear();
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  const r = server.defaultRegion!;
  await page.getByTestId('location-search-input').fill(`${r.chrom}:${r.start}-${r.end}`);
  await page.getByTestId('location-search-submit').click();
  await expect.poll(() => state(page, s => s.start)).toBe(r.start);
  await expect.poll(() => state(page, s => s.panels.filter((p: any) => p.contentType === 'dataset').length)).toBe(2);
  await state(page, (s, st) => st.setState({ readDisplayMode: 'all', allReadsDisplayCap: 50000, backgroundReadCap: null,
    loadAllReads: Object.fromEntries(s.datasets.map((d: any) => [d.id, true])) }));
  await settled(page);
  expect(await state(page, s => s.clusterOrderScope)).toBe('shared');

  // Cluster both samples together (k-means, preview then refit).
  await state(page, s => { s.addCustomPeak(s.start + 700, s.start + 1000, s.chrom); const p = s.getAllPeaks().filter((p: any) => p.isCustom).at(-1); s.replacePeakSelection([p.index]); });
  await state(page, s => { s.setClusterMethod('kmeans'); s.setClusterK(4); });
  await page.getByTestId('cluster-run-button').click(); await idle(page, 'cluster-run-button');
  // The same read carries the same cluster number (label, colour) in both samples.
  const sameLabels = await state(page, s => {
    const keys = s.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => p.stateKey ?? p.datasetId);
    const [a, b] = keys.map((k: string) => s.clusterAssignments[k] ?? {});
    const shared = Object.keys(a).filter(id => id in b);
    return { shared: shared.length, differ: shared.filter(id => a[id] !== b[id]).length, clusters: new Set(Object.values(a)).size };
  });
  expect(sameLabels.shared).toBeGreaterThan(20);
  expect(sameLabels.differ).toBe(0);
  expect(sameLabels.clusters).toBeGreaterThanOrEqual(3);
  expectOneOrder(await drawn(page), 'after clustering');

  // Sample B shows another subset (most reads of its first cluster filtered out): its own means differ.
  await state(page, (s, st) => {
    const ps = s.panels.filter((p: any) => p.contentType === 'dataset');
    const kb = ps[1].stateKey ?? ps[1].datasetId;
    const a = s.clusterAssignments[kb];
    const first = s.clusterOrder[kb][0];
    const keep = Object.keys(a).filter((id, i) => a[id] !== first || i % 5 === 0);
    st.getState().setFilteredReadIds(kb, new Set(keep), { target: 'analysis-filter', label: 'e2e subset' });
  });
  await settled(page);
  await page.getByTestId('sort-run-button').click(); await idle(page, 'sort-run-button');
  expectOneOrder(await drawn(page), 'sorted, linked panels');

  // Navigation unlinked (each panel navigates): the sort still pools both samples into one order.
  await page.getByTestId('nav-mode-perPanel').click();
  await state(page, (s, st) => st.setState({ panels: s.panels.map((p: any) => ({ ...p, linkGroup: null })) }));
  await settled(page);
  await page.getByTestId('sort-run-button').click(); await idle(page, 'sort-run-button');
  expectOneOrder(await drawn(page), 'sorted, unlinked panels');

  // A drag in one panel's read track moves the cluster in every panel.
  await state(page, (s, st) => st.getState().setFilteredReadIds(
    s.panels.filter((p: any) => p.contentType === 'dataset')[1].stateKey ?? s.panels.filter((p: any) => p.contentType === 'dataset')[1].datasetId, null));
  await settled(page);
  const reversed = await state(page, s => {
    const p = s.panels.find((p: any) => p.contentType === 'dataset'); const k = p.stateKey ?? p.datasetId;
    const order = [...s.clusterOrder[k]].reverse(); s.setClusterOrder(k, order); return order;
  });
  await settled(page);
  const afterDrag = await drawn(page);
  expectOneOrder(afterDrag, 'after a drag in panel A');
  for (const seq of Object.values(afterDrag)) expect(seq).toEqual(reversed.filter((c: number) => seq.includes(c)));
  // Same reads, same order: the sidebar strips show the same colours in the same order.
  const strips = await stripColours(page);
  const stripRuns = Object.values(strips);
  expect(stripRuns.length).toBeGreaterThanOrEqual(2);
  // (The clusters that fit on screen: at least two colour bands, the cluster colours.)
  expect(new Set(stripRuns[0]).size).toBeGreaterThanOrEqual(2);
  expect(stripRuns[1]).toEqual(stripRuns[0]);

  // A third panel (a copy of sample A: its own state key, sorted in a request of its own).
  await state(page, s => s.duplicatePanel(s.panels.find((p: any) => p.contentType === 'dataset').id));
  await settled(page);
  // The copy and the original stay in the fit: a drag in sample B moves both (no re-cluster in between).
  await state(page, s => { const ps = s.panels.filter((p: any) => p.contentType === 'dataset'); const k = ps[ps.length - 1].stateKey ?? ps[ps.length - 1].datasetId;
    s.setClusterOrder(k, [...s.clusterOrder[k]].reverse()); });
  await settled(page);
  const dup = await drawn(page);
  expect(Object.keys(dup).length).toBe(3);
  // (A copy starts unclustered, as duplicating always did: the two clustered panels keep one order.)
  expectOneOrder(Object.fromEntries(Object.entries(dup).filter(([, seq]) => seq.length)), 'duplicated, then dragged');
  await page.getByTestId('cluster-run-button').click(); await idle(page, 'cluster-run-button');
  expectOneOrder(await drawn(page), 're-clustered, three panels');
  await page.getByTestId('sort-run-button').click(); await idle(page, 'sort-run-button');
  const three = await drawn(page);
  expect(Object.keys(three).length).toBe(3);
  expectOneOrder(three, 'sorted, three panels');

  // One panel re-clustered on its own (only it selected) on the same features: matched to the fit the others show
  // (per-panel clustering matched to the shared reference), so its numbers are theirs and a drag moves all three.
  const keys3 = await state(page, s => s.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => ({ id: p.id, key: p.stateKey ?? p.datasetId })));
  await state(page, (s, st) => st.setState({ selectedDatasets: new Set([s.panels.filter((p: any) => p.contentType === 'dataset')[1].id]) }));
  await page.getByTestId('cluster-run-button').click(); await idle(page, 'cluster-run-button');
  await state(page, (_s, st) => st.setState({ selectedDatasets: new Set() }));
  const spaces = await state(page, s => s.clusterLabelSpace);
  expect(spaces[keys3[0].key]).toBe(spaces[keys3[2].key]);
  expect(spaces[keys3[1].key]).toBe(spaces[keys3[0].key]);
  // (The copy shows the same reads as sample A: the matched numbers give each read the same cluster in both.)
  const sameReads = await state(page, s => { const ps = s.panels.filter((p: any) => p.contentType === 'dataset');
    const a = s.clusterAssignments[ps[0].stateKey ?? ps[0].datasetId] ?? {}; const c = s.clusterAssignments[ps[1].stateKey ?? ps[1].datasetId] ?? {};
    const common = Object.keys(c).filter(id => id in a); return common.length ? common.filter(id => a[id] === c[id]).length / common.length : 0; });
  expect(sameReads).toBeGreaterThan(0.9);
  await state(page, s => { const k = s.panels.find((p: any) => p.contentType === 'dataset').stateKey ?? s.panels.find((p: any) => p.contentType === 'dataset').datasetId; s.setClusterOrder(k, [...s.clusterOrder[k]].reverse()); });
  await settled(page);
  expectOneOrder(await drawn(page), 'one panel re-clustered alone, matched, then dragged');
  // Clustering all three together again makes them one fit.
  await page.getByTestId('cluster-run-button').click(); await idle(page, 'cluster-run-button');
  expectOneOrder(await drawn(page), 're-clustered together');

  // Undo restores an earlier state: still one order.
  await state(page, s => s.undo());
  await settled(page);
  expectOneOrder(await drawn(page), 'after undo');

  // The parameter: per-panel order lets one panel keep its own.
  await (await orderScopeToggle(page)).click();
  expect(await state(page, s => s.clusterOrderScope)).toBe('per-panel');
  const own = await state(page, s => {
    const ks = s.panels.filter((p: any) => p.contentType === 'dataset').map((p: any) => p.stateKey ?? p.datasetId);
    const before = s.clusterOrder[ks[1]];
    s.setClusterOrder(ks[0], [...s.clusterOrder[ks[0]]].reverse());
    return { before, after: (window as any).__FIBERBROWSER_STORE__.getState().clusterOrder[ks[1]] };
  });
  expect(own.after).toEqual(own.before);
  await (await orderScopeToggle(page)).click();
  await settled(page);
  expectOneOrder(await drawn(page), 'back to the shared order');

  // Panning with dynamic reassignment: reads entering the view take the model's clusters, in the one order.
  await state(page, s => s.setDynamicClustering(true));
  await state(page, (s, st) => st.setState({ start: s.start + 400, end: s.end + 400 }));
  await settled(page); await page.waitForTimeout(1500); await settled(page);
  expectOneOrder(await drawn(page), 'after a pan with dynamic reassignment');
  await state(page, s => s.setDynamicClustering(false));

  // A cluster-tree branch switch: the branch's orders come back lined up.
  await state(page, s => { if (!s.activeClusterTreeNodeId) s.captureActiveClusterTreeNode({ name: 'All reads' }); });
  const nodeId = await state(page, s => s.activeClusterTreeNodeId);
  await state(page, s => { const p = s.panels.find((p: any) => p.contentType === 'dataset'); const k = p.stateKey ?? p.datasetId; s.setClusterOrder(k, [...s.clusterOrder[k]].reverse()); });
  await state(page, s => s.syncActiveClusterTreeNode());
  await state(page, (s, st) => s.applyClusterTreeNode(st.getState().activeClusterTreeNodeId));
  expect(await state(page, s => s.activeClusterTreeNodeId)).toBe(nodeId);
  await settled(page);
  expectOneOrder(await drawn(page), 'after a branch switch');

  // A session saved by 3.1.3 (two samples' orders diverging; no order scope or fits recorded), opened through Open
  // while "Order per panel" is set: it opens with the shared order and its panels lined up.
  const legacy = await state(page, s => {
    const ps = s.panels.filter((p: any) => p.contentType === 'dataset');
    const ks = ps.map((p: any) => p.stateKey ?? p.datasetId);
    const order = s.clusterOrder[ks[0]];
    return { chrom: s.chrom, start: s.start, end: s.end, frontend_state: {
      panels: s.panels, chrom: s.chrom, start: s.start, end: s.end,
      clusterAssignments: s.clusterAssignments, clusterK: s.clusterK, clusterMethod: s.clusterMethod,
      clusterOrder: { ...s.clusterOrder, [ks[1]]: [...order].reverse() },
    } };
  });
  const exported = await page.request.post(`${server.baseUrl}/api/session/export`, { data: legacy });
  expect(exported.ok()).toBe(true);
  const sessionFile = info.outputPath('session-3.1.3.json');
  const { writeFileSync } = await import('node:fs');
  writeFileSync(sessionFile, await exported.text());
  await (await orderScopeToggle(page)).click();
  expect(await state(page, s => s.clusterOrderScope)).toBe('per-panel');
  await page.route(/\/api\/pick_file(?:\?|$)/, route => route.fulfill({ json: { success: true, path: sessionFile, paths: [sessionFile] } }));
  const [imported] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
    page.getByTestId('load-file-button').click(),
  ]);
  expect(imported.ok()).toBe(true);
  await expect.poll(() => state(page, s => Object.keys(s.clusterAssignments).filter(k => Object.keys(s.clusterAssignments[k]).length).length), { timeout: 60_000 }).toBeGreaterThanOrEqual(2);
  await settled(page);
  expect(await state(page, s => s.clusterOrderScope)).toBe('shared');
  expectOneOrder(await drawn(page), 'after opening a 3.1.3 session');
  expect(errors).toEqual([]);
});
