/**
 * End-to-end tests for Checkpoints Phase 1 (foundation):
 * - Checkpoint -> heavy mutation -> restore round-trip with clusters, published refill,
 *   pop-outs (session v2.1 read_pools), read settings, excluded reads, and exact displayed
 *   read identity verification.
 * - Zero duplicate `/api/assign_to_clusters` refill requests during/after restore;
 *   turning refill off returns the original fit.
 * - Global UI preference preservation (darkMode), fresh single-baseline Undo stack,
 *   and A -> B -> A checkpoint switching.
 * - Acknowledged browser capture and restore bridge driven from the HTTP API (Python client path).
 */
import type { Page } from '@playwright/test';
import { mkdtempSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect, startServer, stopServer, pickRandomPort } from './fixtures/server';

const DEMO_BAM_PATH = fileURLToPath(new URL('../../../data/demo/napa_ddda.bam', import.meta.url));

test.use({ fixtureBam: 'demo' });

const CAP = 120;

async function bootClusteredRefilledPage(
  page: Page,
  baseUrl: string,
  region: { chrom: string; start: number; end: number },
) {
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.setViewportSize({ width: 1680, height: 1000 });
  await page.goto(`${baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
  await page.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__?.getState().datasets.length));

  // Configure deterministic read display & capped clustering on the demo region.
  await page.evaluate(({ r, cap }) => {
    const store = window.__FIBERBROWSER_STORE__!;
    const mid = Math.floor((r.start + r.end) / 2);
    const rule = {
      ...(store.getState().peakRules[0] ?? { id: 'ckpt-acc', enabled: true, name: 'Acc', color: '#167dcd' }),
      id: 'ckpt-acc',
      enabled: true,
      name: 'Acc',
    };
    store.setState({
      clusterPreparationCount: 10000,
      clusterMethod: 'kmeans',
      clusterK: 4,
      readDisplayMode: 'all',
      allReadsDisplayCap: cap,
      spanningOnly: false,
      minFootprints: 0,
      minFootprintsAuto: false,
      hideShortEndFootprints: false,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0]),
      peakRules: [rule],
      peaksByRule: { 'ckpt-acc': [{ start: mid - 300, end: mid + 300, index: 0, layer: 0 }] },
      peaksLocked: true,
      darkMode: false,
    } as any);
    store.getState().setViewport(r.chrom, r.start, r.end);
  }, { r: region, cap: CAP });

  await page.waitForFunction(
    (cap: number) => Object.values(window.__FIBERBROWSER_STORE__!.getState().activeReadIds).some(ids => ids.length === cap),
    CAP,
    { timeout: 30_000 },
  );

  // Hold the 2nd (full refinement) cluster_all call so the fit is the capped preview (CAP reads),
  // guaranteeing that focusing a cluster triggers a real published refill that adds new reads.
  let clusterCalls = 0;
  const holdRefinement = async (route: import('@playwright/test').Route) => {
    clusterCalls += 1;
    if (clusterCalls >= 2) return;
    await route.continue();
  };
  await page.route('**/api/cluster_all?*', holdRefinement);
  await page.getByTestId('cluster-run-button').click();
  await expect(page.getByTestId('analysis-progress')).toContainText('Preview shown', { timeout: 30_000 });
  await page.unroute('**/api/cluster_all?*', holdRefinement);

  const fitInfo = await page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const key = Object.keys(s.clusterAssignments)[0];
    const fitted = { ...s.clusterAssignments[key] };
    const counts: Record<number, number> = {};
    for (const c of Object.values(fitted)) {
      if (Number(c) >= 0) counts[Number(c)] = (counts[Number(c)] ?? 0) + 1;
    }
    const sorted = Object.entries(counts)
      .map(([c, n]) => ({ cid: Number(c), n }))
      .sort((a, b) => a.n - b.n);
    return { key, fitted, targetCid: sorted[0].cid, fittedTargetCount: sorted[0].n };
  });

  // Focus the smallest cluster -> triggers a real published refill adding reads from the whole working set.
  const refillDone = page.waitForResponse(
    r => r.url().includes('/api/assign_to_clusters') && r.request().method() === 'POST',
    { timeout: 60_000 },
  );
  await page.evaluate(({ key, cid }) => {
    window.__FIBERBROWSER_STORE__!.getState().setClusterFocus(key, new Set([cid]));
  }, { key: fitInfo.key, cid: fitInfo.targetCid });
  expect((await refillDone).ok()).toBe(true);

  await expect.poll(
    () => page.evaluate((key: string) => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const info = s.clusterRefillInfo?.[key];
      const liveCount = Object.keys(s.clusterAssignments[key] ?? {}).length;
      const baseCount = Object.keys(info?.base ?? {}).length;
      return Boolean(info && info.written && liveCount > baseCount);
    }, fitInfo.key),
    { timeout: 30_000 },
  ).toBe(true);

  await expect.poll(
    () => page.evaluate((key: string) => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const t = s.readTrackStatus?.[key];
      return Boolean(t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
    }, fitInfo.key),
    { timeout: 30_000 },
  ).toBe(true);

  return fitInfo;
}

test('checkpoint -> change -> restore round-trip with clusters, refill, pop-out, and zero duplicate refill calls', async ({ page, server }) => {
  test.setTimeout(150_000);
  const region = server.defaultRegion!;
  const fitInfo = await bootClusteredRefilledPage(page, server.baseUrl, region);

  // Pop out the focused cluster via the UI pop-out dialog (keep source visible so both panels render).
  const popBtn = page.getByTestId('cluster-popout-button');
  if (!(await popBtn.isVisible())) {
    await page.getByTestId('toolbar-group-toggle-cluster').first().click();
  }
  await popBtn.click();
  await expect(page.getByTestId('cluster-popout-dialog')).toBeVisible({ timeout: 15_000 });
  const visibleCids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
    els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
  );
  for (const cid of visibleCids) {
    await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === fitInfo.targetCid);
  }
  await page.getByTestId('popout-mode-freeze').click();
  await page.getByTestId('popout-minimize-source').uncheck();
  const popRespPromise = page.waitForResponse(
    r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST',
    { timeout: 60_000 },
  );
  await page.getByTestId('popout-confirm-button').click();
  const popResp = await popRespPromise;
  expect(popResp.ok(), `pop_out_clusters failed with ${popResp.status()}`).toBe(true);
  await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 15_000 });

  // Wait for BOTH parent and pop-out panels to render and settle completely.
  await expect.poll(
    () => page.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const panels = s.panels.filter((p: any) => p.contentType === 'dataset' && p.datasetId && !p.collapsed);
      if (panels.length < 2) return false;
      return panels.every((p: any) => {
        const key = p.stateKey ?? p.datasetId;
        const t = s.readTrackStatus?.[key];
        return Boolean(t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
      });
    }),
    { timeout: 45_000 },
  ).toBe(true);

  // Record exact Checkpoint A ground truth before capture.
  const snapA = await page.evaluate((parentKey: string) => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const popDs = s.datasets.find((d: any) => d.read_pool?.kind === 'cluster')!;
    const popKey = popDs.id;
    return {
      parentKey,
      popKey,
      popDigest: popDs.read_pool.membership_digest as string,
      popCount: popDs.read_pool.count as number,
      parentActiveIds: [...(s.activeReadIds[parentKey] ?? [])],
      popActiveIds: [...(s.activeReadIds[popKey] ?? [])],
      liveAssignments: { ...(s.clusterAssignments[parentKey] ?? {}) },
      fitBase: { ...(s.clusterRefillInfo[parentKey]?.base ?? {}) },
      refillTotal: s.clusterRefillInfo[parentKey]?.total ?? 0,
      viewport: { chrom: s.chrom, start: s.start, end: s.end },
      minFootprints: s.minFootprints,
      hideShortEndFootprints: s.hideShortEndFootprints,
    };
  }, fitInfo.key);
  expect(snapA.parentActiveIds.length).toBeGreaterThan(0);
  expect(snapA.popActiveIds.length).toBeGreaterThan(0);
  expect(Object.keys(snapA.liveAssignments).length).toBeGreaterThan(Object.keys(snapA.fitBase).length);

  // Capture Checkpoint A via the internal browser checkpoints API.
  const createdA = await page.evaluate(async () => {
    return window.__FIBERBROWSER_CHECKPOINTS__!.createCheckpoint('Checkpoint A: clusters + refill + pop-out');
  });
  expect(createdA.success).toBe(true);
  const cpAId = createdA.checkpoint.id;
  const genAfterA = createdA.workspace_generation;

  // Heavily mutate the workspace: clear clusters, remove pop-out, change read settings, shift viewport, flip darkMode.
  await page.evaluate(async (popId: string) => {
    const store = window.__FIBERBROWSER_STORE__!;
    await fetch(`/api/datasets/${encodeURIComponent(popId)}`, { method: 'DELETE' });
    const st = store.getState();
    store.setState({
      datasets: st.datasets.filter((d: any) => d.id !== popId),
      panels: st.panels.filter((p: any) => p.datasetId !== popId),
      clusterAssignments: {},
      clusterFocus: {},
      clusterRefillInfo: {},
      clusterPatterns: {},
      clusterCentroids: {},
      clusterModelSignature: null,
      minFootprints: 5,
      hideShortEndFootprints: true,
      darkMode: true,
    } as any);
    store.getState().setViewport(st.chrom, st.start + 1500, st.end + 1500);
  }, snapA.popKey);

  await expect.poll(
    () => page.evaluate((parentKey: string) => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const t = s.readTrackStatus?.[parentKey];
      return Boolean(t && !t.loading && !t.stale && s.datasets.length === 1 && t.start === s.start);
    }, snapA.parentKey),
    { timeout: 30_000 },
  ).toBe(true);

  // Capture Checkpoint B of the mutated state.
  const createdB = await page.evaluate(async () => {
    return window.__FIBERBROWSER_CHECKPOINTS__!.createCheckpoint('Checkpoint B: mutated');
  });
  expect(createdB.success).toBe(true);
  const cpBId = createdB.checkpoint.id;

  // Monitor ALL /api/assign_to_clusters requests during and after restore of Checkpoint A -> MUST BE ZERO!
  let refillCallsOnRestore = 0;
  const countRefill = (req: import('@playwright/test').Request) => {
    if (req.url().includes('/api/assign_to_clusters') && req.method() === 'POST') {
      refillCallsOnRestore += 1;
    }
  };
  page.on('request', countRefill);

  const restoredA = await page.evaluate(async (id: string) => {
    const res = await window.__FIBERBROWSER_CHECKPOINTS__!.restoreCheckpoint(id, {
      verifyDisplayedReads: true,
      settleTimeoutMs: 45_000,
    });
    return {
      success: res.success,
      workspace_generation: res.workspace_generation,
      verification: res.verification,
    };
  }, cpAId);

  expect(restoredA.success).toBe(true);
  expect(restoredA.workspace_generation).toBeGreaterThan(genAfterA);
  expect(restoredA.verification.verified, `Displayed read verification failed: ${JSON.stringify(restoredA.verification)}`).toBe(true);

  // Wait 2.0s after restore (past REFILL_WARMUP_MS=1500ms) and assert ZERO duplicate refill passes fired!
  await page.waitForTimeout(2_000);
  expect(refillCallsOnRestore).toBe(0);
  page.off('request', countRefill);

  // Assert exact state parity with Checkpoint A + preserved user darkMode + single fresh Undo baseline.
  const afterA = await page.evaluate(({ parentKey, popKey }) => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const popDs = s.datasets.find((d: any) => d.id === popKey);
    return {
      datasetCount: s.datasets.length,
      popDigest: popDs?.read_pool?.membership_digest ?? null,
      popCount: popDs?.read_pool?.count ?? null,
      parentActiveIds: [...(s.activeReadIds[parentKey] ?? [])],
      popActiveIds: [...(s.activeReadIds[popKey] ?? [])],
      liveAssignments: { ...(s.clusterAssignments[parentKey] ?? {}) },
      fitBase: { ...(s.clusterRefillInfo[parentKey]?.base ?? {}) },
      refillTotal: s.clusterRefillInfo[parentKey]?.total ?? 0,
      viewport: { chrom: s.chrom, start: s.start, end: s.end },
      minFootprints: s.minFootprints,
      hideShortEndFootprints: s.hideShortEndFootprints,
      darkMode: s.darkMode,
      historyLen: s._historyStack.length,
      historyPtr: s._historyPointer,
    };
  }, { parentKey: snapA.parentKey, popKey: snapA.popKey });

  expect(afterA.datasetCount).toBe(2);
  expect(afterA.popDigest).toBe(snapA.popDigest);
  expect(afterA.popCount).toBe(snapA.popCount);
  expect(afterA.parentActiveIds).toEqual(snapA.parentActiveIds);
  expect(afterA.popActiveIds).toEqual(snapA.popActiveIds);
  expect(afterA.liveAssignments).toEqual(snapA.liveAssignments);
  expect(afterA.fitBase).toEqual(snapA.fitBase);
  expect(afterA.refillTotal).toBe(snapA.refillTotal);
  expect(afterA.viewport).toEqual(snapA.viewport);
  expect(afterA.minFootprints).toBe(snapA.minFootprints);
  expect(afterA.hideShortEndFootprints).toBe(snapA.hideShortEndFootprints);
  expect(afterA.darkMode).toBe(true); // user preference preserved across checkpoint restore
  expect(afterA.historyLen).toBe(1);
  expect(afterA.historyPtr).toBe(0);

  // Turning refill OFF immediately returns the exact original fit (`base`) without refitting.
  await page.evaluate(() => {
    window.__FIBERBROWSER_STORE__!.getState().setClusterRefill(false);
  });
  await expect.poll(
    () => page.evaluate((parentKey: string) => window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[parentKey], snapA.parentKey),
    { timeout: 15_000 },
  ).toEqual(snapA.fitBase);

  // Switch to Checkpoint B (no pop-out, shifted viewport, empty refillInfo) and back to Checkpoint A!
  const restoredB = await page.evaluate(async (id: string) => {
    const res = await window.__FIBERBROWSER_CHECKPOINTS__!.restoreCheckpoint(id, {
      verifyDisplayedReads: true,
      settleTimeoutMs: 45_000,
    });
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return {
      verified: res.verification.verified,
      datasetCount: s.datasets.length,
      start: s.start,
      refillKeys: Object.keys(s.clusterRefillInfo ?? {}),
    };
  }, cpBId);
  expect(restoredB.verified).toBe(true);
  expect(restoredB.datasetCount).toBe(1);
  expect(restoredB.start).toBe(snapA.viewport.start + 1500);
  expect(restoredB.refillKeys).toEqual([]);

  // Back to Checkpoint A again with ZERO duplicate refill calls!
  refillCallsOnRestore = 0;
  page.on('request', countRefill);
  const restoredA2 = await page.evaluate(async (id: string) => {
    const res = await window.__FIBERBROWSER_CHECKPOINTS__!.restoreCheckpoint(id, {
      verifyDisplayedReads: true,
      settleTimeoutMs: 45_000,
    });
    return { verified: res.verification.verified };
  }, cpAId);
  expect(restoredA2.verified).toBe(true);
  await page.waitForTimeout(1_000);
  expect(refillCallsOnRestore).toBe(0);
  page.off('request', countRefill);
});

test('HTTP/Python checkpoint bridge captures from and restores into live browser with ack', async ({ page, server }) => {
  test.setTimeout(120_000);
  const region = server.defaultRegion!;
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.setViewportSize({ width: 1600, height: 950 });
  await page.goto(`${server.baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
  await page.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__?.getState().datasets.length));

  // Wait for reads to draw and initial heartbeat to register this browser window on the server.
  await expect.poll(
    () => page.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const key = s.datasets[0]?.id;
      const t = key ? s.readTrackStatus?.[key] : null;
      return Boolean(key && t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
    }),
    { timeout: 30_000 },
  ).toBe(true);

  const beforeBridge = await page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const key = s.datasets[0].id;
    return { key, start: s.start, end: s.end, activeIds: [...(s.activeReadIds[key] ?? [])] };
  });

  // Drive capture from outside the page (same HTTP call Python `client.checkpoint()` makes).
  const capResp = await page.request.post(`${server.baseUrl}/api/checkpoints`, {
    data: {
      name: 'Python bridge checkpoint',
      wait_for_browser: true,
      browser_timeout: 20,
      require_displayed_scope: true,
    },
  });
  expect(capResp.ok(), await capResp.text()).toBe(true);
  const capJson = await capResp.json();
  const cpId = capJson.checkpoint.id as string;

  const detail = await (await page.request.get(`${server.baseUrl}/api/checkpoints/${encodeURIComponent(cpId)}`)).json();
  expect(detail.capture_mode).toBe('browser');
  const scopeResp = await (
    await page.request.get(`${server.baseUrl}/api/checkpoints/${encodeURIComponent(cpId)}/read_scope`)
  ).json();
  expect(scopeResp.scopes[beforeBridge.key].displayed_ids).toEqual(beforeBridge.activeIds);

  // Move the browser to a different genomic window.
  await page.evaluate(({ chrom, start, end }) => {
    window.__FIBERBROWSER_STORE__!.getState().setViewport(chrom, start + 1800, end + 1800);
  }, { chrom: region.chrom, start: region.start, end: region.end });
  await expect.poll(
    () => page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start),
    { timeout: 15_000 },
  ).toBe(region.start + 1800);

  // Drive restore from outside the page (same HTTP call Python `client.restore_checkpoint()` makes).
  const resResp = await page.request.post(`${server.baseUrl}/api/checkpoints/${encodeURIComponent(cpId)}/restore`, {
    data: {
      wait_for_browser: true,
      browser_timeout: 30,
    },
  });
  expect(resResp.ok(), await resResp.text()).toBe(true);
  const resJson = await resResp.json();
  expect(resJson.hydrated).toBe(true);
  expect(resJson.browser_hydration?.status).toBe('hydrated');
  expect(resJson.browser_hydration?.verification?.verified).toBe(true);

  // Live browser UI is back at the original window with exact displayed reads!
  const afterBridge = await page.evaluate((key: string) => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return { start: s.start, end: s.end, activeIds: [...(s.activeReadIds[key] ?? [])] };
  }, beforeBridge.key);
  expect(afterBridge.start).toBe(beforeBridge.start);
  expect(afterBridge.end).toBe(beforeBridge.end);
  expect(afterBridge.activeIds).toEqual(beforeBridge.activeIds);

  // Cleanup checkpoint
  const delResp = await page.request.delete(`${server.baseUrl}/api/checkpoints/${encodeURIComponent(cpId)}`);
  expect(delResp.ok()).toBe(true);
});

test('Phase 2 drawer UI: toolbar button, shortcuts C/Shift+C, rename, pin, compare, branch, auto-checkpoint, and v3.0 session round-trip', async ({ page, server }) => {
  test.setTimeout(150_000);
  const region = server.defaultRegion!;
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.setViewportSize({ width: 1680, height: 1000 });
  await page.goto(`${server.baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
  await page.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__?.getState().datasets.length));

  // Wait for reads to settle
  await expect.poll(
    () => page.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const key = s.datasets[0]?.id;
      const t = key ? s.readTrackStatus?.[key] : null;
      return Boolean(key && t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
    }),
    { timeout: 30_000 },
  ).toBe(true);

  // Record settled initial viewport (auto-jump may narrow to the covered locus).
  const initialVp = await page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return { chrom: s.chrom, start: s.start, end: s.end };
  });

  // Checkpoints toolbar button sits beside Undo/Redo with initial badge 0
  await expect(page.getByTestId('checkpoints-toolbar-button')).toBeVisible();
  await expect(page.getByTestId('checkpoints-count-badge')).toHaveText('0');

  // Shortcut `C` toggles drawer open and closed
  await page.keyboard.press('c');
  await expect(page.getByTestId('checkpoints-drawer')).toBeVisible();
  await page.keyboard.press('c');
  await expect(page.getByTestId('checkpoints-drawer')).toHaveCount(0);

  // Shortcut `Shift+C` opens drawer with Save Checkpoint form ready
  await page.keyboard.press('Shift+C');
  await expect(page.getByTestId('checkpoint-create-form')).toBeVisible();
  await page.getByTestId('checkpoint-name-input').fill('Baseline View');
  await page.getByTestId('checkpoint-description-input').fill('Initial locus');
  await page.getByTestId('checkpoint-save-submit').click();

  // Wait for save to complete and badge count to reach 1
  await expect(page.getByTestId('checkpoints-count-badge')).toHaveText('1', { timeout: 30_000 });
  const list1 = await (await page.request.get(`${server.baseUrl}/api/checkpoints`)).json();
  expect(list1.checkpoints).toHaveLength(1);
  const cpAId = list1.checkpoints[0].id as string;

  // Preview + summary shown on card
  await expect(page.getByTestId(`checkpoint-item-${cpAId}`)).toBeVisible();
  await expect(page.getByTestId(`checkpoint-summary-${cpAId}`)).toContainText('1 dataset');

  // Rename and pin Checkpoint A in the drawer
  await page.getByTestId(`checkpoint-pin-${cpAId}`).click();
  await expect(page.getByTestId(`checkpoint-pinned-badge-${cpAId}`)).toBeVisible({ timeout: 10_000 });
  await page.getByTestId(`checkpoint-rename-${cpAId}`).click();
  await page.getByTestId('checkpoint-rename-input').fill('Baseline Renamed');
  await page.getByTestId('checkpoint-rename-confirm').click();
  await expect(page.getByTestId(`checkpoint-item-${cpAId}`)).toContainText('Baseline Renamed', { timeout: 10_000 });

  // Panning must NOT create any automatic checkpoint!
  await page.evaluate(({ chrom, start, end }) => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    s.setViewport(chrom, start + 1400, end + 1400);
    s.setMinFootprints(4);
  }, initialVp);
  await expect.poll(
    () => page.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      const key = s.datasets[0]?.id;
      const t = key ? s.readTrackStatus?.[key] : null;
      return Boolean(t && !t.loading && !t.stale && t.start === s.start);
    }),
    { timeout: 30_000 },
  ).toBe(true);
  const listAfterPan = await (await page.request.get(`${server.baseUrl}/api/checkpoints`)).json();
  expect(listAfterPan.checkpoints.filter((c: any) => c.kind === 'automatic')).toHaveLength(0);

  // Save Checkpoint B via drawer button
  await page.getByTestId('checkpoint-new-button').click();
  await page.getByTestId('checkpoint-name-input').fill('Shifted View');
  await page.getByTestId('checkpoint-save-submit').click();
  await expect(page.getByTestId('checkpoints-count-badge')).toHaveText('2', { timeout: 30_000 });

  // Open lightweight Compare table and verify viewport & filters differences are shown
  await page.getByTestId('checkpoint-compare-toggle').click();
  await expect(page.getByTestId('checkpoint-compare-table')).toBeVisible({ timeout: 10_000 });
  const changedRows = page.locator('[data-testid="checkpoint-compare-table"] tbody tr[data-changed="true"]');
  expect(await changedRows.count()).toBeGreaterThanOrEqual(1);
  await page.getByTestId('checkpoint-compare-close').click();

  // Restore Baseline Renamed via drawer -> saves automatic pre-restore checkpoint + resets Undo to 1 baseline
  await page.getByTestId(`checkpoint-restore-${cpAId}`).click();
  await expect.poll(
    () => page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start),
    { timeout: 45_000 },
  ).toBe(initialVp.start);
  const historyAfterRestore = await page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return { len: s._historyStack.length, ptr: s._historyPointer, minFp: s.minFootprints };
  });
  expect(historyAfterRestore.len).toBe(1);
  expect(historyAfterRestore.ptr).toBe(0);

  // Automatic pre-restore checkpoint exists and "Return to previous experiment" button is shown
  await expect(page.getByTestId('checkpoint-return-previous-button')).toBeVisible({ timeout: 10_000 });
  await page.getByTestId('checkpoints-auto-toggle').click();
  await expect(page.getByTestId('checkpoints-auto-section')).toContainText('Before restoring Baseline Renamed');

  // Branch from Baseline Renamed -> creates child checkpoint and activates it
  await page.getByTestId(`checkpoint-branch-${cpAId}`).click();
  await page.getByTestId('checkpoint-branch-input').fill('Alt Branch');
  await page.getByTestId('checkpoint-branch-confirm').click();
  await expect(page.getByTestId('checkpoints-manual-list')).toContainText('Alt Branch', { timeout: 45_000 });

  // Export v3.0 session JSON with all checkpoints, verify structure, and re-import cleanly
  const exportResp = await page.request.post(`${server.baseUrl}/api/session/export`, {
    data: { chrom: region.chrom, start: region.start, end: region.end, include_checkpoints: true },
  });
  expect(exportResp.ok(), await exportResp.text()).toBe(true);
  const sessionV3 = await exportResp.json();
  expect(sessionV3.version).toBe('3.0');
  expect(sessionV3.checkpoints.entries.length).toBeGreaterThanOrEqual(3);

  const importResp = await page.request.post(`${server.baseUrl}/api/session/import`, {
    data: { session: sessionV3, import_checkpoints: true },
  });
  expect(importResp.ok(), await importResp.text()).toBe(true);
  const impJson = await importResp.json();
  expect(impJson.results.checkpoints_imported).toBe(sessionV3.checkpoints.entries.length);
});

test('Phase 2 multi-window sync on same workspace: restore in Window 1 synchronizes Window 2', async ({ browser, server }) => {
  test.setTimeout(150_000);
  const region = server.defaultRegion!;
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page1 = await context.newPage();
  const page2 = await context.newPage();

  const setup = async (p: Page) => {
    await p.addInitScript(() => {
      window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
      window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
      localStorage.clear();
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    });
    await p.goto(`${server.baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
    await p.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__?.getState().datasets.length));
    await expect.poll(
      () => p.evaluate(() => {
        const s = window.__FIBERBROWSER_STORE__!.getState();
        const key = s.datasets[0]?.id;
        const t = key ? s.readTrackStatus?.[key] : null;
        return Boolean(key && t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
      }),
      { timeout: 30_000 },
    ).toBe(true);
  };

  await setup(page1);
  await setup(page2);

  const initialVp = await page1.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return { chrom: s.chrom, start: s.start, end: s.end };
  });

  // Page 1 creates Checkpoint A at settled initial region
  const cpA = await page1.evaluate(async () => {
    return (await window.__FIBERBROWSER_CHECKPOINTS__!.createCheckpoint('Window Sync A')).checkpoint.id;
  });

  // Move Page 1 & Page 2 to shifted region
  for (const p of [page1, page2]) {
    await p.evaluate(({ chrom, start, end }) => {
      window.__FIBERBROWSER_STORE__!.getState().setViewport(chrom, start + 1600, end + 1600);
    }, initialVp);
    await expect.poll(() => p.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start), { timeout: 15_000 }).toBe(initialVp.start + 1600);
  }

  // Page 1 opens drawer and restores Checkpoint A -> Page 2 syncs via BroadcastChannel + workspace generation!
  await page1.keyboard.press('c');
  await expect(page1.getByTestId(`checkpoint-restore-${cpA}`)).toBeVisible({ timeout: 15_000 });
  await page1.getByTestId(`checkpoint-restore-${cpA}`).click();

  await expect.poll(() => page1.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start), { timeout: 45_000 }).toBe(initialVp.start);
  await expect.poll(() => page2.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start), { timeout: 45_000 }).toBe(initialVp.start);

  await context.close();
});

test('Phase 2 restart persistence and server crash recovery banner restore state across server restart', async ({ browser }) => {
  test.setTimeout(150_000);
  const sharedScratch = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-ckpt-restart-'));
  const ckptDir = path.join(sharedScratch, 'projects');
  const runtimeFile = path.join(sharedScratch, 'browser_runtime.json');
  const port = await pickRandomPort();

  // Boot server #1 with demo BAM and shared checkpoint dir
  const srv1 = await startServer(DEMO_BAM_PATH, port, {
    runtimeFile,
    env: { FIBERBROWSER_CHECKPOINT_DIR: ckptDir },
  });

  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  try {
    const page1 = await ctx.newPage();
    await page1.addInitScript(() => {
      window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
      window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
      localStorage.clear();
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    });
    const region = { chrom: 'chr19', start: 47_514_500, end: 47_518_500 };
    await page1.goto(`${srv1.baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
    await page1.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__?.getState().datasets.length));
    await expect.poll(
      () => page1.evaluate(() => {
        const s = window.__FIBERBROWSER_STORE__!.getState();
        const key = s.datasets[0]?.id;
        const t = key ? s.readTrackStatus?.[key] : null;
        return Boolean(key && t && !t.loading && !t.stale && (s.activeReadIds[key]?.length ?? 0) > 0);
      }),
      { timeout: 30_000 },
    ).toBe(true);

    const initialVp = await page1.evaluate(() => {
      const s = window.__FIBERBROWSER_STORE__!.getState();
      return { chrom: s.chrom, start: s.start, end: s.end };
    });

    // Save a named checkpoint AND persist a dirty recovery snapshot at a shifted locus
    const savedCpId = await page1.evaluate(async () => {
      return (await window.__FIBERBROWSER_CHECKPOINTS__!.createCheckpoint('Persisted Before Crash')).checkpoint.id;
    });
    await page1.evaluate(({ chrom, start, end }) => {
      window.__FIBERBROWSER_STORE__!.getState().setViewport(chrom, start + 1200, end + 1200);
    }, initialVp);
    await expect.poll(
      () => page1.evaluate((wantStart: number) => {
        const s = window.__FIBERBROWSER_STORE__!.getState();
        const key = s.datasets[0]?.id;
        const t = key ? s.readTrackStatus?.[key] : null;
        return Boolean(s.start === wantStart && t && !t.loading && !t.stale && t.start === wantStart);
      }, initialVp.start + 1200),
      { timeout: 30_000 },
    ).toBe(true);
    const recSaved = await page1.evaluate(async () => window.__FIBERBROWSER_CHECKPOINTS__!.saveRecoverySnapshot({ autoThumbnail: false }));
    expect(recSaved.success).toBe(true);
    expect(recSaved.skipped).toBe(false);
    await page1.close();

    // Simulate hard crash (SIGKILL so launch_state does not record clean_exit)
    srv1.kill('SIGKILL');
    await stopServer(srv1);

    // Boot server #2 (standalone, NO -b arg!) against same checkpoint dir + runtimeFile
    const srv2 = await startServer(null, srv1.port, {
      runtimeFile,
      env: { FIBERBROWSER_CHECKPOINT_DIR: ckptDir },
      extraArgs: ['--standalone'],
    });
    try {
      const page2 = await ctx.newPage();
      await page2.addInitScript(() => {
        window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
        window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
        localStorage.clear();
        sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
        // Ensure IndexedDB has nothing so recovery comes purely from the durable server recovery record!
        try { indexedDB.deleteDatabase('fiberhmm_history'); } catch {}
      });
      await page2.goto(`${srv2.baseUrl}/`);

      // Persisted checkpoint count appears in toolbar AND server crash-recovery banner appears!
      await expect(page2.getByTestId('checkpoints-count-badge')).toHaveText('1', { timeout: 20_000 });
      await expect(page2.getByTestId('server-recovery-banner')).toBeVisible({ timeout: 20_000 });
      await page2.getByTestId('server-recovery-restore-button').click();

      // Exact interrupted workspace (dataset + shifted locus) is recovered!
      await expect.poll(
        () => page2.evaluate(() => ({
          dsCount: window.__FIBERBROWSER_STORE__!.getState().datasets.length,
          start: window.__FIBERBROWSER_STORE__!.getState().start,
        })),
        { timeout: 45_000 },
      ).toEqual({ dsCount: 1, start: initialVp.start + 1200 });

      // Saved checkpoint from launch 1 is also still restorable from the drawer!
      await page2.keyboard.press('c');
      await expect(page2.getByTestId(`checkpoint-item-${savedCpId}`)).toBeVisible({ timeout: 15_000 });
      await page2.getByTestId(`checkpoint-restore-${savedCpId}`).click();
      await expect.poll(
        () => page2.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().start),
        { timeout: 45_000 },
      ).toBe(initialVp.start);
    } finally {
      await stopServer(srv2);
    }
  } finally {
    await ctx.close();
    await stopServer(srv1);
  }
});
