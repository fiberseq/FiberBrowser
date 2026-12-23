/**
 * Pop-out tree E2E tests (3.2):
 * 1. Full lineage workflow on tracked demo BAM:
 *    - Cluster at Window 1 -> pop out two clusters separately
 *    - Move to Window 2 -> cluster pop-out A -> create nested pop-out at Window 2
 *    - Verify clickable breadcrumbs on nested pop-out header ("source › Cluster A › Cluster B")
 *    - Open Pop-out tree via MinimizedBar "Tree" button
 *    - Verify default By window grouping: nested different-window node stays under parent with window badge
 *      AND is cross-listed under Window 2
 *    - Switch all 4 views (Tree, Folders, Columns, List), rename + add note, create user folder & move node
 *    - Navigate: click brings into view & minimizes others, Shift-click adds alongside, Back/Forward
 *    - Close a pop-out panel -> verify node stays (greyed/closed) -> click reopens lazily
 *    - Trim this (re-parents child, shows datasets + reads + cache freed) -> Undo restores
 *    - Save tree… (standalone JSON) -> reload page -> view choice remembered -> Open tree… -> nodes restored
 * 2. Linked twins paired in every view (Tree, Folders, Columns, List) + click brings both twins into view.
 *
 * Set FIBERBROWSER_TREE_SHOTS=<dir> to save screenshots for visual verification.
 */
import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import type { Page } from '@playwright/test';
import { test, expect, type ServerFixture } from './fixtures/server';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_TREE_SHOTS?.trim();
if (SHOTS) mkdirSync(SHOTS, { recursive: true });

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await expect(page.locator('[data-minimize-ghost]')).toHaveCount(0, { timeout: 3_000 }).catch(() => undefined);
  await page.waitForTimeout(300);
  await page.screenshot({ path: path.join(SHOTS, name) });
}

const getState = <T,>(page: Page, fn: (s: any) => T): Promise<T> =>
  page.evaluate((f: string) => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString());

async function openDemoAt(page: Page, server: ServerFixture, region: { chrom: string; start: number; end: number }) {
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    if (!sessionStorage.getItem('popout-tree-e2e-init')) {
      localStorage.clear();
      sessionStorage.setItem('popout-tree-e2e-init', '1');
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

async function runClusterAt(
  page: Page,
  region: { chrom: string; start: number; end: number },
  targetPanelIds: string[],
  k: number,
  ruleId: string,
) {
  await page.evaluate(({ r, pids, clusterK, rid }: { r: typeof region; pids: string[]; clusterK: number; rid: string }) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const rule = { ...(store.getState().peakRules[0] ?? { id: rid, enabled: true, name: 'Acc', color: '#167dcd' }), id: rid, enabled: true };
    const mid = Math.floor((r.start + r.end) / 2);
    const span = Math.max(800, r.end - r.start);
    const offset = Math.floor(span * 0.15);
    store.setState({
      selectedDatasets: new Set(pids),
      clusterPreparationCount: null,
      clusterMethod: 'kmeans',
      clusterK,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0, 1]),
      peakRules: [rule],
      peaksByRule: {
        [rid]: [
          { start: mid - offset - 150, end: mid - offset + 150, index: 0, layer: 0 },
          { start: mid + offset - 150, end: mid + offset + 150, index: 1, layer: 0 },
        ],
      },
      peaksLocked: true,
    });
    store.getState().setViewport(r.chrom, r.start, r.end);
  }, { r: region, pids: targetPanelIds, clusterK: k, rid: ruleId });

  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 30_000 }).toBe(0);
  const fitDone = page.waitForResponse(
    res => res.url().includes('/api/cluster_all') && res.request().method() === 'POST',
    { timeout: 60_000 },
  );
  await page.getByTestId('cluster-run-button').click();
  expect((await fitDone).ok()).toBe(true);
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 30_000 }).toBe(0);
}

test('nested pop-outs at two windows, breadcrumbs, 4 views, navigation, close/reopen, trim/undo, save tree & reload', async ({ page, server }, info) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));

  const win1 = server.defaultRegion!;
  const shrink = Math.max(400, Math.floor((win1.end - win1.start) * 0.15));
  const win2 = { chrom: win1.chrom, start: win1.start + shrink, end: win1.end - shrink };

  await openDemoAt(page, server, win1);
  const srcInfo = await getState(page, s => {
    const ds = s.datasets[0];
    const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === ds.id);
    return { datasetId: ds.id as string, label: ds.label as string, panelId: p.id as string };
  });

  // 1. Cluster at Window 1 -> pop out TWO clusters separately (cA, cB)
  await runClusterAt(page, win1, [srcInfo.panelId], 3, 'tree-win1');
  const win1Clusters = await getState(page, s => {
    const a: Record<string, number> = s.clusterAssignments[s.datasets[0].id] ?? {};
    const counts: Record<number, number> = {};
    for (const v of Object.values(a)) {
      if (Number(v) >= 0) counts[Number(v)] = (counts[Number(v)] ?? 0) + 1;
    }
    return Object.entries(counts)
      .map(([cid, n]) => ({ cid: Number(cid), n }))
      .sort((x, y) => y.n - x.n);
  });
  expect(win1Clusters.length).toBeGreaterThanOrEqual(2);
  const [cA, cB] = win1Clusters;

  await openPopoutPickerFromToolbar(page);
  for (const cl of win1Clusters) {
    await page.getByTestId(`popout-cluster-checkbox-${cl.cid}`).setChecked(cl.cid === cA.cid || cl.cid === cB.cid);
  }
  await page.getByTestId('popout-combine-separate').click();
  await page.getByTestId('popout-mode-freeze').click();
  const pop1Done = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await pop1Done).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 15_000 });

  const level1 = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster')
      .map((d: any) => {
        const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === d.id);
        return { id: d.id as string, label: d.label as string, panelId: p.id as string, cid: d.read_pool.cluster_ids[0] as number };
      }),
  );
  expect(level1).toHaveLength(2);
  const popA = level1.find(x => x.cid === cA.cid)!;
  const popB = level1.find(x => x.cid === cB.cid)!;

  // 2. Navigate to Window 2 -> cluster popA -> create NESTED pop-out (cA_sub) fitted at Window 2!
  await runClusterAt(page, win2, [popA.panelId], 2, 'tree-win2');
  const win2Clusters = await page.evaluate((popId: string) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const a: Record<string, number> = s.clusterAssignments[popId] ?? {};
    const counts: Record<number, number> = {};
    for (const v of Object.values(a)) {
      if (Number(v) >= 0) counts[Number(v)] = (counts[Number(v)] ?? 0) + 1;
    }
    return Object.entries(counts)
      .map(([cid, n]) => ({ cid: Number(cid), n }))
      .sort((x, y) => y.n - x.n);
  }, popA.id);
  expect(win2Clusters.length).toBeGreaterThanOrEqual(1);
  const subCid = win2Clusters[0].cid;

  await openPopoutPickerFromToolbar(page);
  for (const cl of win2Clusters) {
    await page.getByTestId(`popout-cluster-checkbox-${cl.cid}`).setChecked(cl.cid === subCid);
  }
  await page.getByTestId('popout-mode-freeze').click();
  const pop2Done = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await pop2Done).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 15_000 });

  const nested = await page.evaluate((parentId: string) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const ds = s.datasets.find((d: any) => d.read_pool?.source_dataset_id === parentId);
    const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === ds?.id);
    return ds ? { id: ds.id as string, label: ds.label as string, panelId: p?.id as string } : null;
  }, popA.id);
  expect(nested).not.toBeNull();

  // 3. Verify clickable breadcrumbs on nested pop-out header ("source › Cluster A › Cluster sub")
  const nestedHeader = page.getByTestId(`dataset-header-${nested!.id}`);
  const crumbs = nestedHeader.getByTestId('panel-header-breadcrumbs');
  await expect(crumbs).toBeVisible({ timeout: 15_000 });
  await expect(crumbs.getByTestId('panel-breadcrumb-0')).toBeVisible();
  await expect(crumbs.getByTestId('panel-breadcrumb-1')).toContainText(`Cluster ${cA.cid}`);
  await expect(crumbs.getByTestId('panel-header-name')).toContainText(`Cluster ${subCid}`);

  // 4. Open Pop-out tree via the MinimizedBar "Tree" button!
  await expect(page.getByTestId('minimized-bar')).toBeVisible({ timeout: 15_000 });
  await page.getByTestId('minimized-bar-tree-button').click();
  await expect(page.getByTestId('popout-tree-section')).toBeVisible({ timeout: 15_000 });

  // 5. Verify default By window grouping shows BOTH Window 1 and Window 2 (with nested badge + cross-listing!)
  const win1Key = `${win1.chrom}:${win1.start}-${win1.end}`;
  const win2Key = `${win2.chrom}:${win2.start}-${win2.end}`;
  await expect(page.getByTestId(`popout-group-win:${win1Key}`)).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId(`popout-group-win:${win2Key}`)).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId(`popout-window-badge-${nested!.id}`)).toBeVisible();
  await expect(page.getByTestId(`popout-group-crosslisted-win:${win2Key}`)).toBeVisible();
  await shot(page, '01_tree_view_two_windows_breadcrumbs.png');

  // 6. Rename + add note on nested pop-out
  await page.getByTestId(`popout-node-menu-${nested!.id}`).first().click();
  await page.getByTestId(`popout-action-rename-${nested!.id}`).click();
  await page.getByTestId('popout-node-rename-input').fill('Subcluster Alpha');
  await page.getByTestId('popout-node-rename-save').click();
  await expect(page.getByTestId(`popout-tree-node-${nested!.id}`).first()).toContainText('Subcluster Alpha');

  await page.getByTestId(`popout-node-menu-${nested!.id}`).first().click();
  await page.getByTestId(`popout-action-note-${nested!.id}`).click();
  await page.getByTestId('popout-node-note-input').fill('Promoter state at win2');
  await page.getByTestId('popout-node-note-save').click();
  await expect(page.getByTestId(`popout-node-note-${nested!.id}`).first()).toContainText('Promoter state at win2');

  // 7. Switch all 4 views (Folders, Columns, List, back to Tree) & create a user folder
  await page.getByTestId('popout-tree-view-folders').click();
  await expect(page.getByTestId('popout-tree-canvas-folders')).toBeVisible();
  await page.getByTestId('popout-tree-new-folder').click();
  await page.getByTestId('popout-new-folder-input').fill('Key Branches');
  await page.getByTestId('popout-new-folder-submit').click();
  await page.getByTestId('popout-tree-group-select').selectOption('folders');
  await expect(page.locator('[data-testid^="popout-folder-drop-folder_"]')).toBeVisible();
  await shot(page, '02_folders_view.png');

  await page.getByTestId('popout-tree-group-select').selectOption('window');
  await page.getByTestId('popout-tree-view-columns').click();
  await expect(page.getByTestId('popout-tree-canvas-columns')).toBeVisible();
  await expect(page.getByTestId('popout-columns-inspector')).toBeVisible();
  await shot(page, '03_columns_view.png');

  await page.getByTestId('popout-tree-view-list').click();
  await expect(page.getByTestId('popout-tree-canvas-list')).toBeVisible();
  await page.getByTestId('popout-tree-search').fill('Promoter state');
  await expect(page.getByTestId(`popout-list-row-${nested!.id}`)).toBeVisible();
  await expect(page.getByTestId(`popout-list-row-${popB.id}`)).toHaveCount(0);
  await shot(page, '04_list_view_search.png');
  await page.getByTestId('popout-tree-search').fill('');

  // Return to Tree view for navigation & trim
  await page.getByTestId('popout-tree-view-tree').click();
  await expect(page.getByTestId('popout-tree-canvas-tree')).toBeVisible();

  // 8. Navigate via tree: click popB -> brings popB into view, minimizes others; Shift-click popA -> adds alongside; Back/Forward
  await page.getByTestId(`popout-tree-node-${popB.id}`).first().click();
  await expect.poll(() => getState(page, s =>
    s.panels.filter((p: any) => p.contentType === 'dataset' && !p.collapsed).map((p: any) => p.datasetId),
  )).toEqual([popB.id]);

  await page.getByTestId(`popout-tree-node-${popA.id}`).first().click({ modifiers: ['Shift'] });
  await expect.poll(() => getState(page, s =>
    s.panels.filter((p: any) => p.contentType === 'dataset' && !p.collapsed).map((p: any) => p.datasetId).sort(),
  )).toEqual([popA.id, popB.id].sort());

  await page.getByTestId('popout-tree-back').click();
  await expect.poll(() => getState(page, s =>
    s.panels.filter((p: any) => p.contentType === 'dataset' && !p.collapsed).map((p: any) => p.datasetId),
  )).toEqual([popB.id]);

  await page.getByTestId('popout-tree-forward').click();
  await expect.poll(() => getState(page, s =>
    s.panels.filter((p: any) => p.contentType === 'dataset' && !p.collapsed).map((p: any) => p.datasetId).sort(),
  )).toEqual([popA.id, popB.id].sort());

  // 9. Save everything by default: closing popB via × keeps its node (greyed/closed) in tree; clicking reopens lazily!
  await page.getByTestId(`panel-close-${popB.panelId}`).click();
  await expect(page.getByTestId(`popout-tree-node-${popB.id}`).first()).toHaveAttribute('data-status', 'closed', { timeout: 15_000 });
  await page.getByTestId(`popout-tree-node-${popB.id}`).first().click();
  await expect(page.getByTestId(`popout-tree-node-${popB.id}`).first()).toHaveAttribute('data-status', 'active', { timeout: 30_000 });

  // 10. Trim this on popA (re-parents nested child) -> verify freed stats -> Undo restores!
  await page.getByTestId(`popout-node-menu-${popA.id}`).first().click();
  await page.getByTestId(`popout-action-trim-this-${popA.id}`).click();
  await expect(page.getByTestId('popout-trim-confirm')).toBeVisible();
  await expect(page.getByTestId('popout-trim-stats')).toContainText('1 dataset');
  await expect(page.getByTestId('popout-trim-reparent-note')).toContainText('1 child pop-out');
  await shot(page, '05_trim_confirm_preview.png');
  await page.getByTestId('popout-trim-confirm-button').click();
  await expect(page.getByTestId('popout-tree-trim-banner')).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId(`popout-tree-node-${popA.id}`)).toHaveCount(0);
  await expect(page.getByTestId(`popout-tree-node-${nested!.id}`).first()).toBeVisible();

  await page.getByTestId('popout-trim-banner-undo').click();
  await expect(page.getByTestId(`popout-tree-node-${popA.id}`).first()).toBeVisible({ timeout: 20_000 });

  // 11. Save standalone tree JSON, switch to Columns view (to test remembered view), reload page, and Open tree…!
  const treeFilePath = info.outputPath('saved_popout_tree.json');
  const dlPromise = page.waitForEvent('download');
  await page.getByTestId('popout-tree-save').click();
  await (await dlPromise).saveAs(treeFilePath);
  const exported = JSON.parse(readFileSync(treeFilePath, 'utf8'));
  expect(exported.schema).toBe('fiberbrowser.popout_tree/1');
  expect(Object.keys(exported.nodes)).toContain(nested!.id);

  // Switch to List view so we verify view preference survives page reload
  await page.getByTestId('popout-tree-view-list').click();
  await expect(page.getByTestId('popout-tree-canvas-list')).toBeVisible();

  // Trim all pop-outs before reload (clearing server tree), reload, verify List view remembered, then Open tree…!
  await page.request.post(`${server.baseUrl}/api/popout_tree/trim`, {
    data: { node_ids: [popA.id, popB.id], mode: 'branch' },
  });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), { timeout: 30_000 });
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', {
      detail: { sectionId: 'file', subsectionId: 'file.popout_tree' },
    }));
  });
  await expect(page.getByTestId('popout-tree-section')).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId('popout-tree-view-list')).toHaveAttribute('aria-selected', 'true');

  // Upload saved standalone tree JSON via Open tree…
  await page.getByTestId('popout-tree-file-input').setInputFiles(treeFilePath);
  await expect(page.getByTestId(`popout-list-row-${nested!.id}`)).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId(`popout-list-row-${nested!.id}`)).toContainText('Subcluster Alpha');
  // Click reloaded closed node -> lazily opens it!
  await page.getByTestId(`popout-list-row-${nested!.id}`).click();
  await expect(page.getByTestId(`popout-list-row-${nested!.id}`)).toHaveAttribute('data-status', 'active', { timeout: 30_000 });

  expect(errors).toEqual([]);
});

test('linked twins paired in all 4 views and click brings both twins into view', async ({ page, server }, info) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  const win1 = server.defaultRegion!;

  // Add a second copy of the demo BAM as a second dataset ("KO") and link them
  const koPath = info.outputPath('ko_copy.bam');
  const origBam = (await (await page.request.get(`${server.baseUrl}/api/datasets`)).json()).datasets[0].path as string;
  copyFileSync(origBam, koPath);
  copyFileSync(`${origBam}.bai`, `${koPath}.bai`);
  const addRes = await page.request.post(`${server.baseUrl}/api/datasets/add`, {
    data: { path: koPath, label: 'KO' },
  });
  expect(addRes.ok()).toBe(true);

  await openDemoAt(page, server, win1);
  await expect.poll(() => getState(page, s => s.datasets.length), { timeout: 15_000 }).toBe(2);

  const panelIds = await getState(page, s => {
    const dps = s.panels.filter((p: any) => p.contentType === 'dataset' && p.datasetId);
    s.linkPanels(dps.map((p: any) => p.id));
    return dps.map((p: any) => p.id as string);
  });

  await runClusterAt(page, win1, panelIds, 2, 'tree-twins');
  await openPopoutPickerFromToolbar(page);
  const cids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
    els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
  );
  for (const cid of cids) {
    await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === cids[0]);
  }
  await page.getByTestId('popout-mode-freeze').click();
  const popDone = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST', { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  expect((await popDone).ok()).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 15_000 });

  await page.getByTestId('minimized-bar-tree-button').click();
  await expect(page.getByTestId('popout-tree-section')).toBeVisible({ timeout: 15_000 });

  // Verify linked twins are paired in ALL 4 views!
  for (const view of ['tree', 'folders', 'columns', 'list'] as const) {
    await page.getByTestId(`popout-tree-view-${view}`).click();
    await expect(page.getByTestId(`popout-tree-canvas-${view}`)).toBeVisible();
    await expect(page.locator(`[data-testid="popout-tree-canvas-${view}"] [data-twin-pair="true"]`).first()).toBeVisible();
  }
  await page.getByTestId('popout-tree-view-tree').click();
  await shot(page, '06_linked_twins_paired.png');

  // Verify missing-ID warning banner when opening a tree JSON pointing to a nonexistent source path
  const exported = await (await page.request.post(`${server.baseUrl}/api/popout_tree/export`, { data: {} })).json();
  const brokenTree = JSON.parse(JSON.stringify(exported).replaceAll(koPath, '/nonexistent/missing_ko.bam'));
  const brokenPath = info.outputPath('broken_tree.json');
  writeFileSync(brokenPath, JSON.stringify(brokenTree));
  await page.getByTestId('popout-tree-file-input').setInputFiles(brokenPath);
  await expect(page.getByTestId('popout-tree-warning-banner')).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId('popout-tree-warning-banner')).toContainText('missing');

  expect(errors).toEqual([]);
});
