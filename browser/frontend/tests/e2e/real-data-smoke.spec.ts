/**
 * Permanent local owner-scale real-data smoke gate.
 *
 * Skipped automatically unless all four required env vars are set:
 *   FIBERBROWSER_REALDATA_BAM_A      — path to real BAM A
 *   FIBERBROWSER_REALDATA_BAM_B      — path to real BAM B
 *   FIBERBROWSER_REALDATA_GENOME_DIR — local genomes folder (symlinked into scratch HOME; never downloaded)
 *   FIBERBROWSER_REALDATA_LOCUS      — target locus chrom:start-end
 *
 * Optional env vars:
 *   FIBERBROWSER_REALDATA_LABEL_A    — display label for BAM A (default: BAM A stem)
 *   FIBERBROWSER_REALDATA_LABEL_B    — display label for BAM B (default: BAM B stem)
 *   FIBERBROWSER_REALDATA_GENOME     — genome id expected to load locally (default: dm6)
 *   FIBERBROWSER_REALDATA_LOCUS_B    — optional second locus covered by BAM B when A/B cover disjoint loci
 *   FIBERBROWSER_REALDATA_BAM_B_CO   — optional second BAM sharing coverage at LOCUS for linked two-panel pop-out
 *   FIBERBROWSER_REALDATA_LABEL_B_CO — display label for BAM_B_CO
 *   FIBERBROWSER_REALDATA_TIMINGS_OUT — optional JSON path for structured timing output
 */
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, rmdirSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import type { Page, Request } from '@playwright/test';
import { test, expect } from './fixtures/nativeDialogs';
import { panelButton, pickRandomPort, startServer, stopServer } from './fixtures/server';

const RAW_BAM_A = process.env.FIBERBROWSER_REALDATA_BAM_A?.trim() || '';
const RAW_BAM_B = process.env.FIBERBROWSER_REALDATA_BAM_B?.trim() || '';
const RAW_GENOME_DIR = process.env.FIBERBROWSER_REALDATA_GENOME_DIR?.trim() || '';
const LOCUS_RAW = process.env.FIBERBROWSER_REALDATA_LOCUS?.trim() || '';
const LOCUS_B_RAW = process.env.FIBERBROWSER_REALDATA_LOCUS_B?.trim() || '';
const RAW_BAM_B_CO = process.env.FIBERBROWSER_REALDATA_BAM_B_CO?.trim() || '';
const GENOME_ID = process.env.FIBERBROWSER_REALDATA_GENOME?.trim() || 'dm6';
const TIMINGS_OUT = process.env.FIBERBROWSER_REALDATA_TIMINGS_OUT?.trim() || '';

const BAM_A = RAW_BAM_A ? path.resolve(RAW_BAM_A) : '';
const BAM_B = RAW_BAM_B ? path.resolve(RAW_BAM_B) : '';
const GENOME_DIR = RAW_GENOME_DIR ? path.resolve(RAW_GENOME_DIR) : '';
const BAM_B_CO = RAW_BAM_B_CO ? path.resolve(RAW_BAM_B_CO) : '';

const LABEL_A = process.env.FIBERBROWSER_REALDATA_LABEL_A?.trim()
  || (BAM_A ? path.basename(BAM_A).replace(/\.bam$/i, '') : 'Dataset A');
const LABEL_B = process.env.FIBERBROWSER_REALDATA_LABEL_B?.trim()
  || (BAM_B ? path.basename(BAM_B).replace(/\.bam$/i, '') : 'Dataset B');
const LABEL_B_CO = process.env.FIBERBROWSER_REALDATA_LABEL_B_CO?.trim()
  || (BAM_B_CO ? path.basename(BAM_B_CO).replace(/\.bam$/i, '') : 'Dataset B2');

const STATUS_BUDGET_MS = 2_000;
const PROGRESS_VISIBLE_BUDGET_MS = 1_000;
const CLUSTER_BUDGET_MS = 30_000;
const SMALL_PAN_BUDGET_MS = 2_000;
const POPOUT_AFTER_REFILL_BUDGET_MS = 5_000;

interface Locus {
  chrom: string;
  start: number;
  end: number;
}

function parseLocus(raw: string): Locus | null {
  const m = raw.replace(/,/g, '').match(/^([^:]+):(\d+)-(\d+)$/);
  if (!m) return null;
  const start = Number(m[2]);
  const end = Number(m[3]);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
  return { chrom: m[1], start, end };
}

const LOCUS = parseLocus(LOCUS_RAW);
const LOCUS_B = parseLocus(LOCUS_B_RAW);
// Skip ONLY when none of the required real-data env vars are configured; if any are supplied
// (e.g. malformed locus or nonexistent BAM path), fail loudly instead of silently skipping.
const REALDATA_ENV_CONFIGURED = Boolean(RAW_BAM_A || RAW_BAM_B || RAW_GENOME_DIR || LOCUS_RAW);

function assertValidRealdataConfig() {
  expect(BAM_A && existsSync(BAM_A), `FIBERBROWSER_REALDATA_BAM_A missing or unreadable: ${RAW_BAM_A}`).toBe(true);
  expect(BAM_B && existsSync(BAM_B), `FIBERBROWSER_REALDATA_BAM_B missing or unreadable: ${RAW_BAM_B}`).toBe(true);
  expect(GENOME_DIR && existsSync(GENOME_DIR), `FIBERBROWSER_REALDATA_GENOME_DIR missing or unreadable: ${RAW_GENOME_DIR}`).toBe(true);
  expect(LOCUS, `FIBERBROWSER_REALDATA_LOCUS invalid (expected chrom:start-end): ${LOCUS_RAW}`).not.toBeNull();
  if (LOCUS_B_RAW) {
    expect(LOCUS_B, `FIBERBROWSER_REALDATA_LOCUS_B invalid (expected chrom:start-end): ${LOCUS_B_RAW}`).not.toBeNull();
  }
}

const allTimings: Record<string, unknown> = {};

function recordTiming(section: string, key: string, value: unknown) {
  let merged: Record<string, unknown> = allTimings;
  if (TIMINGS_OUT && existsSync(TIMINGS_OUT)) {
    try {
      merged = { ...JSON.parse(readFileSync(TIMINGS_OUT, 'utf8')), ...allTimings };
    } catch { /* keep in-memory map */ }
  }
  const bucket = ((merged[section] as Record<string, unknown> | undefined) ?? {}) as Record<string, unknown>;
  bucket[key] = value;
  merged[section] = bucket;
  allTimings[section] = bucket;
  if (TIMINGS_OUT) {
    mkdirSync(path.dirname(TIMINGS_OUT), { recursive: true });
    writeFileSync(TIMINGS_OUT, JSON.stringify(merged, null, 2));
  }
}

function makeScratchHomeWithGenomes(genomeDir: string): { home: string; checkpointDir: string; cleanup: () => void } {
  const scratchHome = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-home-'));
  const checkpointDir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-ckpt-'));
  const dotFh = path.join(scratchHome, '.fiberhmm');
  const genomesLink = path.join(dotFh, 'genomes');
  mkdirSync(dotFh, { recursive: true });
  symlinkSync(genomeDir, genomesLink);
  return {
    home: scratchHome,
    checkpointDir,
    cleanup: () => {
      // Remove only our dedicated checkpoint temp dir (never touch real genomes or symlink targets).
      try { rmSync(checkpointDir, { recursive: true, force: true }); } catch { /* ignore */ }
      // Unlink only our symlink (never follow symlinks or touch real genomes), then remove empty scratch dirs.
      try { unlinkSync(genomesLink); } catch { /* ignore */ }
      try { rmdirSync(dotFh); } catch { /* ignore */ }
      try { rmdirSync(scratchHome); } catch { /* ignore */ }
    },
  };
}

const getState = <T,>(page: Page, fn: (s: any) => T): Promise<T> =>
  page.evaluate((f: string) => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString());

const PROGRESS_SELECTOR = [
  '[data-testid="startup-overlay"]',
  '[data-testid="panel-busy"]',
  '[data-testid="activity-indicator"]',
  '[data-testid="read-track-loading-card"]',
  '[data-testid="analysis-progress"]',
].join(', ');

async function isAnyProgressVisible(page: Page): Promise<boolean> {
  return page.evaluate((sel: string) => {
    const els = document.querySelectorAll(sel);
    for (const el of els) {
      const rect = el.getBoundingClientRect();
      const style = window.getComputedStyle(el);
      if (rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0') {
        return true;
      }
    }
    return false;
  }, PROGRESS_SELECTOR).catch(() => false);
}

/**
 * Watch an async operation that triggers a server request, measuring both total
 * elapsed duration and how quickly visible progress appears while pending.
 * Fails if the operation stays pending >= PROGRESS_VISIBLE_BUDGET_MS without
 * showing visible progress within PROGRESS_VISIBLE_BUDGET_MS.
 */
async function watchPendingWithProgress<T>(
  page: Page,
  opLabel: string,
  action: () => Promise<T>,
  options: { requireProgressIfPendingMs?: number } = {},
): Promise<{ result: T; elapsedMs: number; progressDelayMs: number | null }> {
  const startedAt = Date.now();
  let done = false;
  let progressDelayMs: number | null = null;
  const poller = (async () => {
    while (!done) {
      if (progressDelayMs === null && await isAnyProgressVisible(page)) {
        progressDelayMs = Date.now() - startedAt;
      }
      await new Promise(r => setTimeout(r, 75));
    }
  })();

  let result: T;
  let elapsedMs = 0;
  try {
    result = await action();
    elapsedMs = Date.now() - startedAt;
  } finally {
    done = true;
    await poller;
  }
  const threshold = options.requireProgressIfPendingMs ?? PROGRESS_VISIBLE_BUDGET_MS;
  if (elapsedMs >= threshold) {
    expect(
      progressDelayMs,
      `${opLabel} was pending for ${elapsedMs} ms (>= ${threshold} ms) without showing startup overlay or progress indicator`,
    ).not.toBeNull();
    expect(
      progressDelayMs!,
      `${opLabel} progress indicator took ${progressDelayMs} ms to appear (budget <= ${PROGRESS_VISIBLE_BUDGET_MS} ms)`,
    ).toBeLessThanOrEqual(PROGRESS_VISIBLE_BUDGET_MS);
  }
  return { result, elapsedMs, progressDelayMs };
}

async function openPopoutPickerFromToolbar(page: Page) {
  const btn = page.getByTestId('cluster-popout-button');
  if (!(await btn.isVisible())) {
    await page.getByTestId('toolbar-group-toggle-cluster').first().click();
  }
  await expect(btn).toBeVisible({ timeout: 15_000 });
  await btn.click();
  await expect(page.getByTestId('cluster-popout-dialog')).toBeVisible({ timeout: 15_000 });
}

interface StartupMeasurements {
  statusLatenciesMs: number[];
  maxStatusMs: number;
  autoJumpMs: number;
  initialReadsMs: number;
  startupProgressDelayMs: number | null;
}

async function bootAndMeasureStartup(
  page: Page,
  baseUrl: string,
  expectedDatasets: number,
): Promise<StartupMeasurements> {
  const statusStartTimes = new Map<Request, number>();
  const statusLatenciesMs: number[] = [];
  let trackingStartup = true;

  page.on('request', req => {
    if (trackingStartup && req.url().includes('/api/status')) {
      statusStartTimes.set(req, Date.now());
    }
  });
  page.on('response', res => {
    const req = res.request();
    const t0 = statusStartTimes.get(req);
    if (t0 !== undefined) {
      statusStartTimes.delete(req);
      const elapsed = Date.now() - t0;
      statusLatenciesMs.push(elapsed);
      expect(res.ok(), `GET /api/status returned HTTP ${res.status()}`).toBe(true);
      expect(
        elapsed,
        `GET ${new URL(req.url()).pathname}${new URL(req.url()).search} took ${elapsed} ms during startup (budget < ${STATUS_BUDGET_MS} ms)`,
      ).toBeLessThan(STATUS_BUDGET_MS);
    }
  });

  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    if (!sessionStorage.getItem('realdata-smoke-init')) {
      localStorage.clear();
      sessionStorage.setItem('realdata-smoke-init', '1');
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
    }
  });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1680, height: 1050 });

  const bootStart = Date.now();
  const { result: autoJumpInfo, progressDelayMs: startupProgressDelayMs } = await watchPendingWithProgress(
    page,
    'startup + initial read load',
    async () => {
      await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
      // Verify auto-jump moved away from the opening default viewport (chr2L:1,000,000-1,020,000)
      // to a covered region (including valid covered regions on chr2L outside the default coords).
      await page.waitForFunction(
        (n: number) => {
          const st = (window as any).__FIBERBROWSER_STORE__?.getState();
          if (!st || st.datasets.length !== n || !st.chrom) return false;
          return !(st.chrom === 'chr2L' && st.start === 1000000 && st.end === 1020000);
        },
        expectedDatasets,
        { timeout: 30_000 },
      );
      const autoJumpMs = Date.now() - bootStart;
      // Wait for at least one dataset to settle and draw reads at the auto-jumped viewport.
      await expect.poll(
        () => page.evaluate(() => {
          const st = (window as any).__FIBERBROWSER_STORE__?.getState();
          if (!st) return false;
          const statuses = Object.values(st.readTrackStatus ?? {}) as any[];
          return statuses.some(
            t => t && !t.loading && !t.stale && !t.fetchFailed
              && t.chrom === st.chrom && t.start === st.start && t.end === st.end && t.displayed > 0,
          );
        }),
        { timeout: 90_000 },
      ).toBe(true);
      const initialReadsMs = Date.now() - bootStart;
      return { autoJumpMs, initialReadsMs };
    },
  );

  // Ensure the expected local genome autoloaded cleanly (zero downloads under dead proxy).
  await expect.poll(
    () => page.evaluate((gid: string) => {
      const s = (window as any).__FIBERBROWSER_STORE__?.getState();
      return Boolean(s && s.currentGenome === gid && s.hasFasta);
    }, GENOME_ID),
    { timeout: 30_000 },
  ).toBe(true);
  trackingStartup = false;

  const bodyText = await page.evaluate(() => document.body.innerText);
  expect(bodyText).not.toMatch(/failed to fetch/i);
  expect(statusLatenciesMs.length).toBeGreaterThan(0);

  return {
    statusLatenciesMs,
    maxStatusMs: Math.max(...statusLatenciesMs),
    autoJumpMs: autoJumpInfo.autoJumpMs,
    initialReadsMs: autoJumpInfo.initialReadsMs,
    startupProgressDelayMs,
  };
}

/**
 * Trigger a real published cluster refill (hiding all clusters except one so useClusterRefill
 * runs an eligible publish=true /api/assign_to_clusters pass, not just an unpublished warm-up)
 * and verify HTTP 200 OK + populated clusterRefillInfo before restoring full cluster focus.
 */
async function verifyPublishedRefill(
  page: Page,
  expectedDatasetIds: string[],
): Promise<{ elapsedMs: number; countsByDataset: Record<string, Record<string, number>> }> {
  expect(expectedDatasetIds.length).toBeGreaterThan(0);
  const startedAt = Date.now();
  const seenPublished = new Set<string>();

  const publishedPromise = new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      page.off('response', onResp);
      reject(new Error(`Timed out waiting for published /api/assign_to_clusters for ${expectedDatasetIds.join(', ')} (saw: ${[...seenPublished].join(', ')})`));
    }, 120_000);
    const onResp = (res: import('@playwright/test').Response) => {
      if (!res.url().includes('/api/assign_to_clusters') || res.request().method() !== 'POST') return;
      let body: any = null;
      try { body = res.request().postDataJSON(); } catch { /* ignore */ }
      if (body?.publish === false) return; // ignore unpublished warm-up
      if (!res.ok()) {
        clearTimeout(timer);
        page.off('response', onResp);
        reject(new Error(`Published /api/assign_to_clusters failed with HTTP ${res.status()}`));
        return;
      }
      for (const dsId of (body?.dataset_ids ?? []) as string[]) {
        if (expectedDatasetIds.includes(dsId)) seenPublished.add(dsId);
      }
      if (expectedDatasetIds.every(id => seenPublished.has(id))) {
        clearTimeout(timer);
        page.off('response', onResp);
        resolve();
      }
    };
    page.on('response', onResp);
  });

  // Hide all clusters except Cluster 0 on every eligible panel to trigger a real published refill.
  await page.evaluate((dsIds: string[]) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    for (const dsId of dsIds) {
      const assigns = st.clusterAssignments[dsId] ?? {};
      const cids = [...new Set(Object.values(assigns).map(Number).filter(n => n >= 0))].sort((a, b) => a - b);
      if (cids.length >= 2) {
        st.setClusterFocus(dsId, new Set([cids[0]]));
      }
    }
  }, expectedDatasetIds);

  await publishedPromise;
  const elapsedMs = Date.now() - startedAt;

  // Verify clusterRefillInfo recorded the published pass for every expected dataset.
  await expect.poll(
    () => page.evaluate((dsIds: string[]) => {
      const st = (window as any).__FIBERBROWSER_STORE__.getState();
      return dsIds.every(id => {
        const info = st.clusterRefillInfo?.[id];
        return Boolean(info && info.total > 0 && info.written);
      });
    }, expectedDatasetIds),
    { timeout: 30_000 },
  ).toBe(true);

  const countsByDataset = await page.evaluate((dsIds: string[]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    const out: Record<string, Record<string, number>> = {};
    for (const id of dsIds) {
      out[id] = { ...(st.clusterRefillInfo?.[id]?.counts ?? {}) };
    }
    return out;
  }, expectedDatasetIds);

  // Restore full cluster visibility (unfocus) before subsequent pop-out steps.
  await page.evaluate((dsIds: string[]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const dsId of dsIds) st.setClusterFocus(dsId, new Set());
  }, expectedDatasetIds);
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 60_000 }).toBe(0);
  return { elapsedMs, countsByDataset };
}

async function runFullLinkedPopoutWorkflow(
  page: Page,
  baseUrl: string,
  locus: Locus,
  labelA: string,
  labelB: string,
  section: string,
  expectedRefillCounts?: Record<string, Record<string, number>>,
) {
  const sourcePanels = await getState(page, s =>
    s.panels
      .filter((p: any) => p.contentType === 'dataset' && p.datasetId && !p.collapsed)
      .map((p: any) => {
        const ds = s.datasets.find((d: any) => d.id === p.datasetId);
        return {
          panelId: p.id as string,
          datasetId: p.datasetId as string,
          label: (ds?.label ?? p.datasetId) as string,
          linkGroup: p.linkGroup as string | null,
        };
      }),
  );
  expect(sourcePanels).toHaveLength(2);
  const srcA = sourcePanels.find(p => p.label === labelA) ?? sourcePanels[0];
  const srcB = sourcePanels.find(p => p.label === labelB) ?? sourcePanels[1];

  // Pick a cluster ID present in BOTH linked panels.
  const sharedCluster = await getState(page, s => {
    const aMap: Record<string, number> = s.clusterAssignments[s.datasets[0].id] ?? {};
    const bMap: Record<string, number> = s.clusterAssignments[s.datasets[1].id] ?? {};
    const countsA: Record<number, number> = {};
    const countsB: Record<number, number> = {};
    for (const cid of Object.values(aMap)) {
      if (Number(cid) >= 0) countsA[Number(cid)] = (countsA[Number(cid)] ?? 0) + 1;
    }
    for (const cid of Object.values(bMap)) {
      if (Number(cid) >= 0) countsB[Number(cid)] = (countsB[Number(cid)] ?? 0) + 1;
    }
    const both = Object.keys(countsA)
      .map(Number)
      .filter(cid => (countsB[cid] ?? 0) > 0)
      .sort((x, y) => Math.min(countsA[y], countsB[y]) - Math.min(countsA[x], countsB[x]));
    return both.length ? { cid: both[0], countA: countsA[both[0]], countB: countsB[both[0]] } : null;
  });
  expect(sharedCluster, 'Expected at least one shared cluster ID across both linked panels').not.toBeNull();
  const targetCid = sharedCluster!.cid;

  // 1) Pop out ONE cluster from the two linked panels -> two separate datasets "<labelA> · Cluster N" and "<labelB> · Cluster N".
  await openPopoutPickerFromToolbar(page);
  await expect(page.getByTestId('popout-mode-follow')).toBeChecked();
  await expect(page.getByTestId('popout-minimize-source')).toBeChecked();

  const visibleCids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
    els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
  );
  for (const cid of visibleCids) {
    await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === targetCid);
  }
  await expect(page.getByTestId('popout-preview')).toContainText(`${labelA} · Cluster ${targetCid}`);
  await expect(page.getByTestId('popout-preview')).toContainText(`${labelB} · Cluster ${targetCid}`);

  const popRes = await watchPendingWithProgress(page, 'linked pop-out materialization', async () => {
    const respPromise = page.waitForResponse(
      r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST',
      { timeout: 120_000 },
    );
    await page.getByTestId('popout-confirm-button').click();
    const resp = await respPromise;
    expect(resp.ok(), `pop_out_clusters failed with ${resp.status()}`).toBe(true);
    await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });
    return resp;
  });
  recordTiming(section, 'popout_linked_ms', popRes.elapsedMs);
  recordTiming(section, 'popout_linked_progress_delay_ms', popRes.progressDelayMs);
  expect(
    popRes.elapsedMs,
    `Linked pop-out took ${popRes.elapsedMs} ms after refill was available (budget < ${POPOUT_AFTER_REFILL_BUDGET_MS} ms)`,
  ).toBeLessThan(POPOUT_AFTER_REFILL_BUDGET_MS);

  const popouts = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster')
      .map((d: any) => {
        const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === d.id);
        return {
          id: d.id as string,
          label: d.label as string,
          pool: d.read_pool,
          panelId: p?.id as string,
          popOutOf: p?.popOutOf as string | undefined,
        };
      }),
  );
  expect(popouts.map(p => p.label).sort()).toEqual([`${labelA} · Cluster ${targetCid}`, `${labelB} · Cluster ${targetCid}`].sort());
  const popA = popouts.find(p => p.label === `${labelA} · Cluster ${targetCid}`)!;
  const popB = popouts.find(p => p.label === `${labelB} · Cluster ${targetCid}`)!;
  expect(popA.pool.source_dataset_id).toBe(srcA.datasetId);
  expect(popB.pool.source_dataset_id).toBe(srcB.datasetId);
  expect(popA.pool.count).toBeGreaterThan(0);
  expect(popB.pool.count).toBeGreaterThan(0);
  if (expectedRefillCounts) {
    const expA = expectedRefillCounts[srcA.datasetId]?.[String(targetCid)];
    const expB = expectedRefillCounts[srcB.datasetId]?.[String(targetCid)];
    if (expA !== undefined) {
      expect(popA.pool.count, `Pop-out ${popA.label} count must equal full refill-assigned count`).toBe(expA);
    }
    if (expB !== undefined) {
      expect(popB.pool.count, `Pop-out ${popB.label} count must equal full refill-assigned count`).toBe(expB);
    }
  }
  recordTiming(section, 'popout_counts', { popout_a: popA.pool.count, popout_b: popB.pool.count });

  // Both sources are in the minimized bar; minimizing a pop-out shows "pop-out of <source>".
  await expect(page.getByTestId('minimized-bar')).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId(`minimized-label-${srcA.panelId}`)).toBeVisible();
  await expect(page.getByTestId(`minimized-label-${srcB.panelId}`)).toBeVisible();
  await page.getByTestId(`panel-minimize-${popA.panelId}`).click();
  await expect(page.getByTestId(`minimized-popout-${popA.panelId}`)).toContainText(`pop-out of ${labelA}`);
  await page.getByTestId(`minimized-label-${popA.panelId}`).click();
  await expect(page.getByTestId(`minimized-label-${popA.panelId}`)).toHaveCount(0);

  // Wait for both pop-out panels to render reads and verify full working-set counts + maxed display reads.
  await expect.poll(
    () => page.evaluate(({ ids, win }: { ids: string[]; win: Locus }) => {
      const st = (window as any).__FIBERBROWSER_STORE__?.getState();
      if (!st) return false;
      return ids.every(id => {
        const t = st.readTrackStatus?.[id];
        return Boolean(t && !t.loading && !t.stale && !t.fetchFailed
          && t.chrom === win.chrom && t.start === win.start && t.end === win.end && t.displayed > 0);
      });
    }, { ids: [popA.id, popB.id], win: locus }),
    { timeout: 90_000 },
  ).toBe(true);
  const popDisplayFit = await page.evaluate(({ idA, idB }: { idA: string; idB: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const tA = s.readTrackStatus?.[idA];
    const tB = s.readTrackStatus?.[idB];
    return {
      cap: s.allReadsDisplayCap as number,
      mode: s.readDisplayMode as string,
      aDisplayed: (tA?.displayed ?? 0) as number,
      bDisplayed: (tB?.displayed ?? 0) as number,
      aWorking: (tA?.working ?? 0) as number,
      bWorking: (tB?.working ?? 0) as number,
      aWarning: (tA?.warning ?? null) as string | null,
      bWarning: (tB?.warning ?? null) as string | null,
    };
  }, { idA: popA.id, idB: popB.id });
  expect(popDisplayFit.aWarning ?? '', `Pop-out ${popA.label} must not show partial-load failure`).not.toContain('Could not load every read');
  expect(popDisplayFit.bWarning ?? '', `Pop-out ${popB.label} must not show partial-load failure`).not.toContain('Could not load every read');
  expect(popDisplayFit.aWorking, `Pop-out ${popA.label} working set must match pool count`).toBe(popA.pool.count);
  expect(popDisplayFit.bWorking, `Pop-out ${popB.label} working set must match pool count`).toBe(popB.pool.count);

  // Switch briefly to 'all' display mode to prove deep pop-outs max out allReadsDisplayCap (e.g. 2000),
  // then restore the original display mode ('fit').
  const prevDisplayMode = popDisplayFit.mode;
  await page.evaluate(() => {
    (window as any).__FIBERBROWSER_STORE__.setState({ readDisplayMode: 'all' });
  });
  await expect.poll(
    () => page.evaluate(({ idA, idB, expA, expB, win }: { idA: string; idB: string; expA: number; expB: number; win: Locus }) => {
      const st = (window as any).__FIBERBROWSER_STORE__?.getState();
      if (!st) return false;
      const tA = st.readTrackStatus?.[idA];
      const tB = st.readTrackStatus?.[idB];
      return Boolean(
        tA && !tA.loading && !tA.stale && !tA.fetchFailed && tA.chrom === win.chrom && tA.start === win.start && tA.end === win.end && tA.displayed === expA
        && tB && !tB.loading && !tB.stale && !tB.fetchFailed && tB.chrom === win.chrom && tB.start === win.start && tB.end === win.end && tB.displayed === expB,
      );
    }, {
      idA: popA.id,
      idB: popB.id,
      expA: Math.min(popA.pool.count, popDisplayFit.cap),
      expB: Math.min(popB.pool.count, popDisplayFit.cap),
      win: locus,
    }),
    { timeout: 60_000 },
  ).toBe(true);
  const popDisplayAll = await page.evaluate(({ idA, idB }: { idA: string; idB: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    return {
      cap: s.allReadsDisplayCap as number,
      aDisplayedAll: (s.readTrackStatus?.[idA]?.displayed ?? 0) as number,
      bDisplayedAll: (s.readTrackStatus?.[idB]?.displayed ?? 0) as number,
    };
  }, { idA: popA.id, idB: popB.id });
  recordTiming(section, 'popout_displayed', { ...popDisplayFit, ...popDisplayAll });
  if (popA.pool.count >= popDisplayAll.cap) {
    expect(
      popDisplayAll.aDisplayedAll,
      `Deep cluster pop-out ${popA.label} (${popA.pool.count} members) must max out display cap (${popDisplayAll.cap})`,
    ).toBe(popDisplayAll.cap);
  }
  if (popB.pool.count >= popDisplayAll.cap) {
    expect(
      popDisplayAll.bDisplayedAll,
      `Deep cluster pop-out ${popB.label} (${popB.pool.count} members) must max out display cap (${popDisplayAll.cap})`,
    ).toBe(popDisplayAll.cap);
  }
  await page.evaluate((mode: string) => {
    (window as any).__FIBERBROWSER_STORE__.setState({ readDisplayMode: mode });
  }, prevDisplayMode);
  await expect.poll(
    () => page.evaluate(({ ids, win }: { ids: string[]; win: Locus }) => {
      const st = (window as any).__FIBERBROWSER_STORE__?.getState();
      if (!st) return false;
      return ids.every(id => {
        const t = st.readTrackStatus?.[id];
        return Boolean(t && !t.loading && !t.stale && !t.fetchFailed
          && t.chrom === win.chrom && t.start === win.start && t.end === win.end && t.displayed > 0);
      });
    }, { ids: [popA.id, popB.id], win: locus }),
    { timeout: 60_000 },
  ).toBe(true);

  // 2) Co-cluster TFs across the TWO pop-outs in ONE /api/cluster_all fit (sources excluded).
  await page.evaluate((r: Locus) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    const rule = { ...(st.peakRules[0] ?? { id: 'real-tf', enabled: true, name: 'TF', color: '#d97706' }), id: 'real-tf', enabled: true };
    const span = r.end - r.start;
    const p1 = r.start + Math.floor(span * 0.35);
    const p2 = r.start + Math.floor(span * 0.65);
    const popPanelIds = st.panels
      .filter((p: any) => p.contentType === 'dataset' && !p.collapsed)
      .map((p: any) => p.id);
    store.setState({
      selectedDatasets: new Set(popPanelIds),
      clusterPreparationCount: 5000,
      clusterMethod: 'kmeans',
      clusterK: 3,
      clusterPeakMode: 'tf',
      selectedPeaks: new Set([0, 1]),
      peakRules: [rule],
      peaksByRule: {
        'real-tf': [
          { start: p1 - 150, end: p1 + 150, index: 0, layer: 0 },
          { start: p2 - 150, end: p2 + 150, index: 1, layer: 0 },
        ],
      },
      peaksLocked: true,
    });
  }, locus);

  let tfDatasets: string[] = [];
  const tfRes = await watchPendingWithProgress(page, 'TF co-clustering across two pop-outs', async () => {
    const reqPromise = page.waitForRequest(req => {
      if (!req.url().includes('/api/cluster_all') || req.method() !== 'POST') return false;
      const body = req.postDataJSON();
      tfDatasets = (body.dataset_ids ?? []).slice().sort();
      return true;
    }, { timeout: 60_000 });
    const respPromise = page.waitForResponse(
      r => r.url().includes('/api/cluster_all') && r.request().method() === 'POST',
      { timeout: 60_000 },
    );
    await page.getByTestId('cluster-run-button').click();
    await reqPromise;
    const resp = await respPromise;
    expect(resp.ok(), `TF cluster_all failed with ${resp.status()}`).toBe(true);
    return resp.json();
  });
  expect(tfDatasets).toEqual([popA.id, popB.id].sort());
  expect(Object.keys(tfRes.result.results?.[popA.id]?.assignments ?? {}).length).toBeGreaterThan(0);
  expect(Object.keys(tfRes.result.results?.[popB.id]?.assignments ?? {}).length).toBeGreaterThan(0);
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 90_000 }).toBe(0);
  recordTiming(section, 'tf_cocluster_popouts_ms', tfRes.elapsedMs);

  // 3) Plots shows TWO dataset groups (Compare A - B enabled).
  const plotsStart = Date.now();
  await page.keyboard.press('p');
  const ws = page.getByTestId('plots-workspace');
  await expect(ws).toBeVisible({ timeout: 20_000 });
  await ws.getByTestId('plots-type-size-enrichment').click();
  await ws.getByTestId('plots-source-all_footprints').click();
  await ws.getByTestId('plots-group-dataset').click();
  const plot = ws.getByTestId('plots-size-plot');
  await expect(plot).toHaveAttribute('data-state', 'current', { timeout: 120_000 });
  await expect(plot.getByTestId('plots-size-panel')).toHaveCount(2);
  await expect(ws.getByTestId('plots-compare-diff')).toBeEnabled();
  recordTiming(section, 'plots_two_groups_ms', Date.now() - plotsStart);
  await page.getByTestId('workspace-browser').click();
  await expect(ws).toBeHidden({ timeout: 15_000 });

  // 4) Quantify shows TWO dataset groups (UI card + backend API).
  const quantStart = Date.now();
  await panelButton(page, 'quantify-window').first().click();
  const quantHost = page.getByTestId('quant-host-card');
  await expect(quantHost).toBeVisible({ timeout: 20_000 });
  await quantHost.getByTestId('quant-comparison').selectOption('datasets');
  await expect(quantHost).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
  await expect(quantHost).toContainText(popA.label);
  await expect(quantHost).toContainText(popB.label);
  const qApi = await page.request.post(`${baseUrl}/api/meta_locus/quantify?min_footprints=5`, {
    data: {
      region: `${locus.chrom}:${locus.start}-${locus.end}`,
      dataset_ids: [popA.id, popB.id],
      window_genomic: [locus.start, locus.end],
      min_footprints: 5,
      spec: { comparison: 'datasets', measures: ['layer:tf', 'layer:nuc'], readSource: 'fetch' },
    },
  });
  expect(qApi.ok()).toBe(true);
  const qJson = await qApi.json();
  expect((qJson.result?.groups ?? []).map((g: { id: string }) => g.id).sort()).toEqual([`ds:${popA.id}`, `ds:${popB.id}`].sort());
  recordTiming(section, 'quantify_two_groups_ms', Date.now() - quantStart);
  await page.getByTestId('analysis-panel-header-quantify-window').getByRole('button', { name: 'Close panel' }).click();
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow(null));

  // 4b) Checkpoints Phase 1 round-trip on real data: clusters + published refill + pop-outs ->
  // heavy mutation -> restore with zero duplicate refill passes and exact displayed-read verification.
  const ckptStart = Date.now();
  const prevDarkMode = await getState(page, s => Boolean(s.darkMode));
  // Trigger a real published refill on BOTH TF-clustered pop-outs while keeping focus active so
  // Checkpoint A captures live clusters + refill + pop-outs together.
  const popRefillDone = new Promise<void>((resolve, reject) => {
    const seen = new Set<string>();
    const timer = setTimeout(() => {
      page.off('response', onResp);
      reject(new Error(`Timed out waiting for pop-out published refill (saw: ${[...seen].join(', ')})`));
    }, 120_000);
    const onResp = (res: import('@playwright/test').Response) => {
      if (!res.url().includes('/api/assign_to_clusters') || res.request().method() !== 'POST') return;
      let body: any = null;
      try { body = res.request().postDataJSON(); } catch { /* ignore */ }
      if (body?.publish === false) return;
      if (!res.ok()) {
        clearTimeout(timer);
        page.off('response', onResp);
        reject(new Error(`Pop-out published refill failed with HTTP ${res.status()}`));
        return;
      }
      for (const dsId of (body?.dataset_ids ?? []) as string[]) {
        if (dsId === popA.id || dsId === popB.id) seen.add(dsId);
      }
      if (seen.has(popA.id) && seen.has(popB.id)) {
        clearTimeout(timer);
        page.off('response', onResp);
        resolve();
      }
    };
    page.on('response', onResp);
  });
  await page.evaluate((dsIds: string[]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const dsId of dsIds) {
      const assigns = st.clusterAssignments[dsId] ?? {};
      const cids = [...new Set(Object.values(assigns).map(Number).filter(n => n >= 0))].sort((a, b) => a - b);
      if (cids.length >= 2) st.setClusterFocus(dsId, new Set([cids[0]]));
    }
  }, [popA.id, popB.id]);
  await popRefillDone;
  await expect.poll(
    () => page.evaluate((dsIds: string[]) => {
      const s = (window as any).__FIBERBROWSER_STORE__.getState();
      return dsIds.every(id => {
        const info = s.clusterRefillInfo?.[id];
        return Boolean(info && info.total > 0 && info.written);
      });
    }, [popA.id, popB.id]),
    { timeout: 60_000 },
  ).toBe(true);

  // Capture Checkpoint A first (collectCheckpointState waits for React & ReadTrack to settle post-refill),
  // then read the settled ground truth so activeReadIds reflects the post-refill display cohort.
  const createStart = Date.now();
  const cpARes = await page.evaluate(async () =>
    (window as any).__FIBERBROWSER_CHECKPOINTS__.createCheckpoint('Real-data clusters + refill + pop-outs'),
  );
  expect(cpARes.success).toBe(true);
  const cpAId = cpARes.checkpoint.id as string;
  const genBeforeMut = cpARes.workspace_generation as number;
  const ckptCreateMs = Date.now() - createStart;

  const ckptTruth = await page.evaluate(({ idA, idB }: { idA: string; idB: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const dA = s.datasets.find((d: any) => d.id === idA);
    const dB = s.datasets.find((d: any) => d.id === idB);
    return {
      activeA: [...(s.activeReadIds[idA] ?? [])],
      activeB: [...(s.activeReadIds[idB] ?? [])],
      liveA: { ...(s.clusterAssignments[idA] ?? {}) },
      liveB: { ...(s.clusterAssignments[idB] ?? {}) },
      baseA: { ...(s.clusterRefillInfo[idA]?.base ?? {}) },
      baseB: { ...(s.clusterRefillInfo[idB]?.base ?? {}) },
      digestA: dA?.read_pool?.membership_digest as string,
      countA: dA?.read_pool?.count as number,
      digestB: dB?.read_pool?.membership_digest as string,
      countB: dB?.read_pool?.count as number,
      minFootprints: s.minFootprints as number,
    };
  }, { idA: popA.id, idB: popB.id });

  // Mutate heavily: delete popB, clear clusters/refills, raise minFootprints, shift viewport, flip darkMode.
  await page.evaluate(async ({ dropId, r, nextDark }: { dropId: string; r: Locus; nextDark: boolean }) => {
    await fetch(`/api/datasets/${encodeURIComponent(dropId)}`, { method: 'DELETE' });
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    store.setState({
      datasets: st.datasets.filter((d: any) => d.id !== dropId),
      panels: st.panels.filter((p: any) => p.datasetId !== dropId),
      clusterAssignments: {},
      clusterFocus: {},
      clusterRefillInfo: {},
      clusterPatterns: {},
      clusterCentroids: {},
      clusterModelSignature: null,
      minFootprints: 8,
      darkMode: nextDark,
    });
    store.getState().setViewport(r.chrom, r.start + 1200, r.end + 1200);
  }, { dropId: popB.id, r: locus, nextDark: !prevDarkMode });
  await expect.poll(
    () => page.evaluate((idA: string) => {
      const s = (window as any).__FIBERBROWSER_STORE__.getState();
      const t = s.readTrackStatus?.[idA];
      return Boolean(t && !t.loading && !t.stale && t.start === s.start && s.datasets.filter((d: any) => d.read_pool?.kind === 'cluster').length === 1);
    }, popA.id),
    { timeout: 60_000 },
  ).toBe(true);

  let refillCallsDuringRestore = 0;
  const onRestoreRefill = (req: Request) => {
    if (req.url().includes('/api/assign_to_clusters') && req.method() === 'POST') {
      refillCallsDuringRestore += 1;
    }
  };
  page.on('request', onRestoreRefill);

  const restoreStart = Date.now();
  const restoreRes = await page.evaluate(async (id: string) => {
    const res = await (window as any).__FIBERBROWSER_CHECKPOINTS__.restoreCheckpoint(id, {
      verifyDisplayedReads: true,
      settleTimeoutMs: 90_000,
    });
    return {
      success: res.success,
      workspace_generation: res.workspace_generation,
      verification: res.verification,
    };
  }, cpAId);
  const ckptRestoreMs = Date.now() - restoreStart;

  expect(restoreRes.success).toBe(true);
  expect(restoreRes.workspace_generation).toBeGreaterThan(genBeforeMut);
  expect(
    restoreRes.verification.verified,
    `Real-data checkpoint verification failed: ${JSON.stringify(restoreRes.verification)}`,
  ).toBe(true);
  // Wait past REFILL_WARMUP_MS (1500ms) to verify zero duplicate refill passes fire on restore.
  await page.waitForTimeout(2_000);
  expect(refillCallsDuringRestore).toBe(0);
  page.off('request', onRestoreRefill);

  const afterCkpt = await page.evaluate(({ idA, idB }: { idA: string; idB: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const dA = s.datasets.find((d: any) => d.id === idA);
    const dB = s.datasets.find((d: any) => d.id === idB);
    return {
      activeA: [...(s.activeReadIds[idA] ?? [])],
      activeB: [...(s.activeReadIds[idB] ?? [])],
      liveA: { ...(s.clusterAssignments[idA] ?? {}) },
      liveB: { ...(s.clusterAssignments[idB] ?? {}) },
      baseA: { ...(s.clusterRefillInfo[idA]?.base ?? {}) },
      baseB: { ...(s.clusterRefillInfo[idB]?.base ?? {}) },
      digestA: dA?.read_pool?.membership_digest ?? null,
      countA: dA?.read_pool?.count ?? null,
      digestB: dB?.read_pool?.membership_digest ?? null,
      countB: dB?.read_pool?.count ?? null,
      minFootprints: s.minFootprints as number,
      darkMode: Boolean(s.darkMode),
      historyLen: s._historyStack.length,
    };
  }, { idA: popA.id, idB: popB.id });

  expect(afterCkpt.digestA).toBe(ckptTruth.digestA);
  expect(afterCkpt.countA).toBe(ckptTruth.countA);
  expect(afterCkpt.digestB).toBe(ckptTruth.digestB);
  expect(afterCkpt.countB).toBe(ckptTruth.countB);
  expect(afterCkpt.activeA).toEqual(ckptTruth.activeA);
  expect(afterCkpt.activeB).toEqual(ckptTruth.activeB);
  expect(afterCkpt.liveA).toEqual(ckptTruth.liveA);
  expect(afterCkpt.liveB).toEqual(ckptTruth.liveB);
  expect(afterCkpt.baseA).toEqual(ckptTruth.baseA);
  expect(afterCkpt.baseB).toEqual(ckptTruth.baseB);
  expect(afterCkpt.minFootprints).toBe(ckptTruth.minFootprints);
  expect(afterCkpt.darkMode).toBe(!prevDarkMode);
  expect(afterCkpt.historyLen).toBe(1);

  // Clean up focus & darkMode so Steps 5 and 6 proceed on the standard unfocused state.
  await page.evaluate(({ dsIds, origDark }: { dsIds: string[]; origDark: boolean }) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    for (const dsId of dsIds) st.setClusterFocus(dsId, new Set());
    store.setState({ darkMode: origDark });
  }, { dsIds: [popA.id, popB.id], origDark: prevDarkMode });
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 60_000 }).toBe(0);
  recordTiming(section, 'checkpoint_roundtrip_ms', Date.now() - ckptStart);
  recordTiming(section, 'checkpoint_create_ms', ckptCreateMs);
  recordTiming(section, 'checkpoint_restore_ms', ckptRestoreMs);
  recordTiming(section, 'checkpoint_refill_calls_on_restore', refillCallsDuringRestore);
  recordTiming(section, 'checkpoint_displayed_counts', { pop_a: afterCkpt.activeA.length, pop_b: afterCkpt.activeB.length });

  // 5) Session v2.1 save & reopen restores both pop-outs, digests, counts, and minimized bar.
  // Keep private session JSON in a disposable temp dir (never Playwright's shared output dir) and unlink in finally.
  const sessStart = Date.now();
  const sessDir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-session-'));
  const sessionPath = path.join(sessDir, 'realdata-popout-session.json');
  try {
    const dlPromise = page.waitForEvent('download');
    await page.getByTestId('save-session-button').click();
    await (await dlPromise).saveAs(sessionPath);
    const saved = JSON.parse(readFileSync(sessionPath, 'utf8'));
    expect(saved.version).toBe('2.1');
    expect(Object.keys(saved.read_pools ?? {}).length).toBeGreaterThanOrEqual(2);

    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), { timeout: 30_000 });
    await page.route(/\/api\/pick_file(?:\?|$)/, route =>
      route.fulfill({ json: { success: true, path: sessionPath, paths: [sessionPath] } }),
    );
    const [imported] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST', { timeout: 120_000 }),
      page.getByTestId('load-file-button').click(),
    ]);
    expect(imported.ok()).toBe(true);
    await expect.poll(
      () => getState(page, s => s.datasets.filter((d: any) => d.read_pool?.kind === 'cluster').length),
      { timeout: 60_000 },
    ).toBe(2);
    const restored = await getState(page, s =>
      s.datasets
        .filter((d: any) => d.read_pool?.kind === 'cluster')
        .map((d: any) => ({
          label: d.label as string,
          count: d.read_pool.count as number,
          digest: d.read_pool.membership_digest as string,
        })),
    );
    const rA = restored.find(r => r.label === popA.label)!;
    const rB = restored.find(r => r.label === popB.label)!;
    expect(rA && rB).toBeTruthy();
    expect(rA.digest).toBe(popA.pool.membership_digest);
    expect(rA.count).toBe(popA.pool.count);
    expect(rB.digest).toBe(popB.pool.membership_digest);
    expect(rB.count).toBe(popB.pool.count);
    await expect(page.getByTestId('minimized-bar')).toBeVisible();
    recordTiming(section, 'session_roundtrip_ms', Date.now() - sessStart);
  } finally {
    try { unlinkSync(sessionPath); } catch { /* ignore */ }
    try { rmdirSync(sessDir); } catch { /* ignore */ }
  }

  // 6) Follow grows on zoom-out; Freeze does not.
  // Restore srcB (smaller BAM -> fast real-data Follow/Freeze zoom-out test) on a narrow window inside locus.
  const followStart = Date.now();
  const narrowStart = locus.start + Math.floor((locus.end - locus.start) * 0.25);
  const narrowEnd = locus.start + Math.floor((locus.end - locus.start) * 0.55);
  const narrowWin: Locus = { chrom: locus.chrom, start: narrowStart, end: narrowEnd };

  // Unminimize srcB so we can cluster it cleanly on narrowWin, pop out Follow + Freeze, and zoom out to locus.
  const restoredSrcB = await page.evaluate((targetLabel: string) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const ds = s.datasets.find((d: any) => !d.read_pool && d.label === targetLabel) ?? s.datasets.find((d: any) => !d.read_pool);
    const p = s.panels.find((x: any) => x.contentType === 'dataset' && x.datasetId === ds?.id);
    return { datasetId: ds.id as string, panelId: p.id as string, label: ds.label as string };
  }, labelB);
  await page.getByTestId(`minimized-label-${restoredSrcB.panelId}`).click();
  await expect(page.getByTestId(`minimized-label-${restoredSrcB.panelId}`)).toHaveCount(0);

  await page.evaluate(({ pid, win }: { pid: string; win: Locus }) => {
    const store = (window as any).__FIBERBROWSER_STORE__;
    const st = store.getState();
    const rule = { ...(st.peakRules[0] ?? { id: 'ff-acc', enabled: true, name: 'Acc', color: '#167dcd' }), id: 'ff-acc', enabled: true };
    const mid = Math.floor((win.start + win.end) / 2);
    // Unlink srcB for this Follow/Freeze check so we only pop out from srcB cleanly.
    const panels = st.panels.map((p: any) => (p.id === pid ? { ...p, linkGroup: null } : p));
    store.setState({
      panels,
      selectedDatasets: new Set([pid]),
      clusterPreparationCount: 5000,
      allReadsDisplayCap: 150,
      clusterMethod: 'kmeans',
      clusterK: 2,
      clusterPeakMode: 'accessibility',
      selectedPeaks: new Set([0]),
      peakRules: [rule],
      peaksByRule: { 'ff-acc': [{ start: mid - 250, end: mid + 250, index: 0, layer: 0 }] },
      peaksLocked: true,
    });
    st.setViewport(win.chrom, win.start, win.end);
  }, { pid: restoredSrcB.panelId, win: narrowWin });

  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
  // Cluster srcB on narrowWin; hold background refill so the initial pop-outs capture narrowWin's fit reads,
  // then zooming out to the wider locus expands Follow via /read_pool/refresh while Freeze stays fixed.
  const holdRefill = (route: import('@playwright/test').Route) => route.abort('failed');
  await page.route('**/api/assign_to_clusters*', holdRefill);
  let narrowClusterCount = 0;
  const narrowFitDone = new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => { page.off('response', onResp); reject(new Error('narrowWin cluster_all timed out')); }, 60_000);
    const onResp = (res: import('@playwright/test').Response) => {
      if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
      if (!res.ok()) { clearTimeout(timer); page.off('response', onResp); reject(new Error(`narrowWin cluster_all HTTP ${res.status()}`)); return; }
      narrowClusterCount += 1;
      // Full fit has no viewports[].read_ids display restriction (or is the 2nd response after preview).
      let body: any = null;
      try { body = res.request().postDataJSON(); } catch { /* ignore */ }
      const isDisplayPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
      if (!isDisplayPreview || narrowClusterCount >= 2) {
        clearTimeout(timer);
        page.off('response', onResp);
        resolve();
      }
    };
    page.on('response', onResp);
  });
  await page.getByTestId('cluster-run-button').click();
  await narrowFitDone;
  await expect.poll(
    () => page.evaluate((dsId: string) => {
      const s = (window as any).__FIBERBROWSER_STORE__.getState();
      return Object.keys(s.clusterAssignments[dsId] ?? {}).length;
    }, restoredSrcB.datasetId),
    { timeout: 30_000 },
  ).toBeGreaterThan(20);
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 60_000 }).toBe(0);
  await page.unroute('**/api/assign_to_clusters*', holdRefill);

  // Pop out Cluster 0 in FOLLOW mode (fit reads only, keep source visible).
  await openPopoutPickerFromToolbar(page);
  const ffCids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
    els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
  );
  for (const cid of ffCids) {
    await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === ffCids[0]);
  }
  await page.getByTestId('popout-mode-follow').click();
  if (await page.getByTestId('popout-include-refill').isVisible()) {
    await page.getByTestId('popout-include-refill').uncheck();
  }
  await page.getByTestId('popout-minimize-source').uncheck();
  const followPop = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters'), { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  const followResp = await followPop;
  expect(followResp.ok(), `Follow pop_out_clusters failed with ${followResp.status()}`).toBe(true);
  const followJson = await followResp.json();
  const followId = followJson.datasets[0].id as string;

  // Pop out the SAME cluster in FREEZE mode (fit reads only, minimize source).
  await page.evaluate((pid: string) => {
    (window as any).__FIBERBROWSER_STORE__.setState({ selectedDatasets: new Set([pid]) });
  }, restoredSrcB.panelId);
  await openPopoutPickerFromToolbar(page);
  for (const cid of ffCids) {
    await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === ffCids[0]);
  }
  await page.getByTestId('popout-mode-freeze').click();
  if (await page.getByTestId('popout-include-refill').isVisible()) {
    await page.getByTestId('popout-include-refill').uncheck();
  }
  await page.getByTestId('popout-minimize-source').check();
  const freezePop = page.waitForResponse(r => r.url().includes('/api/datasets/pop_out_clusters'), { timeout: 60_000 });
  await page.getByTestId('popout-confirm-button').click();
  const freezeResp = await freezePop;
  expect(freezeResp.ok(), `Freeze pop_out_clusters failed with ${freezeResp.status()}`).toBe(true);
  const freezeJson = await freezeResp.json();
  const freezeId = freezeJson.datasets[0].id as string;

  const beforeFF = await page.evaluate(({ fId, zId }: { fId: string; zId: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const f = s.datasets.find((d: any) => d.id === fId);
    const z = s.datasets.find((d: any) => d.id === zId);
    return {
      followCount: f.read_pool.count as number,
      freezeCount: z.read_pool.count as number,
      freezeDigest: z.read_pool.membership_digest as string,
    };
  }, { fId: followId, zId: freezeId });
  expect(beforeFF.followCount).toBe(beforeFF.freezeCount);
  expect(beforeFF.followCount).toBeGreaterThan(0);

  const startFollowMembers = new Set<string>(
    (await (await page.request.get(`${baseUrl}/api/datasets/${followId}/read_pool?include_members=true`)).json()).members,
  );

  // Zoom out to full locus -> Follow refreshes and grows; Freeze stays identical!
  const refreshDone = page.waitForResponse(
    r => r.url().includes(`/api/datasets/${followId}/read_pool/refresh`) && r.request().method() === 'POST',
    { timeout: 90_000 },
  );
  await page.evaluate((r: Locus) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, locus);
  expect((await refreshDone).ok()).toBe(true);

  await expect.poll(
    () => page.evaluate((id: string) =>
      (window as any).__FIBERBROWSER_STORE__.getState().datasets.find((d: any) => d.id === id)?.read_pool?.count ?? 0,
      followId,
    ),
    { timeout: 60_000 },
  ).toBeGreaterThan(beforeFF.followCount);

  const afterFF = await page.evaluate(({ fId, zId }: { fId: string; zId: string }) => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    const f = s.datasets.find((d: any) => d.id === fId);
    const z = s.datasets.find((d: any) => d.id === zId);
    return {
      followCount: f.read_pool.count as number,
      followGen: f.read_pool.generation as number,
      freezeCount: z.read_pool.count as number,
      freezeGen: z.read_pool.generation as number,
      freezeDigest: z.read_pool.membership_digest as string,
    };
  }, { fId: followId, zId: freezeId });
  expect(afterFF.followCount).toBeGreaterThan(beforeFF.followCount);
  expect(afterFF.followGen).toBeGreaterThanOrEqual(2);
  expect(afterFF.freezeCount).toBe(beforeFF.freezeCount);
  expect(afterFF.freezeGen).toBe(1);
  expect(afterFF.freezeDigest).toBe(beforeFF.freezeDigest);

  const afterFollowMembers = new Set<string>(
    (await (await page.request.get(`${baseUrl}/api/datasets/${followId}/read_pool?include_members=true`)).json()).members,
  );
  for (const rid of startFollowMembers) {
    expect(afterFollowMembers.has(rid)).toBe(true);
  }
  recordTiming(section, 'follow_vs_freeze_ms', Date.now() - followStart);
  recordTiming(section, 'follow_growth', { before: beforeFF.followCount, after: afterFF.followCount, freeze: afterFF.freezeCount });

  // 7) Pop-out tree on real owner-scale data: MinimizedBar Tree button, linked twins paired in every view,
  //    window grouping (nearest gene when GTF is loaded + coords), breadcrumbs, click + Back/Forward, Trim + Undo, standalone export check.
  const treeStart = Date.now();
  const treeShots = process.env.FIBERBROWSER_TREE_SHOTS?.trim();
  if (treeShots) mkdirSync(treeShots, { recursive: true });
  await expect(page.getByTestId('minimized-bar-tree-button')).toBeVisible({ timeout: 15_000 });
  await page.getByTestId('minimized-bar-tree-button').click();
  await expect(page.getByTestId('popout-tree-section')).toBeVisible({ timeout: 15_000 });

  // Resolve current IDs for the restored linked twins (matching labels across Step 5 session reload).
  const liveTwins = await getState(page, s =>
    s.datasets
      .filter((d: any) => d.read_pool?.kind === 'cluster' && d.read_pool?.twin_group_id)
      .map((d: any) => ({ id: d.id as string, label: d.label as string })),
  );
  const livePopA = liveTwins.find((d: { label: string }) => d.label === popA.label)?.id ?? popA.id;
  const livePopB = liveTwins.find((d: { label: string }) => d.label === popB.label)?.id ?? popB.id;

  // Verify default window grouping carries coords (and nearest gene label when GTF is loaded) and linked twins are paired across all 4 views.
  const winKey = `${locus.chrom}:${locus.start}-${locus.end}`;
  const treeApiJson = await (await page.request.get(`${baseUrl}/api/popout_tree`)).json();
  const expectedGeneLabel = treeApiJson.nodes?.[livePopA]?.window_gene_label as string | null | undefined;
  await expect(page.getByTestId(`popout-group-win:${winKey}`)).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId(`popout-group-label-win:${winKey}`)).toContainText(locus.chrom);
  if (expectedGeneLabel) {
    await expect(page.getByTestId(`popout-group-label-win:${winKey}`)).toContainText(expectedGeneLabel);
  }
  for (const view of ['tree', 'folders', 'columns', 'list'] as const) {
    await page.getByTestId(`popout-tree-view-${view}`).click();
    await expect(page.getByTestId(`popout-tree-canvas-${view}`)).toBeVisible();
    await expect(page.locator(`[data-testid="popout-tree-canvas-${view}"] [data-twin-pair="true"]`).first()).toBeVisible();
  }
  await page.getByTestId('popout-tree-view-tree').click();
  if (treeShots) {
    await page.waitForTimeout(300);
    await page.screenshot({ path: path.join(treeShots, '07_realdata_tree_twins.png') });
  }

  // Click linked twin livePopA -> brings BOTH livePopA & livePopB into view, minimizes followId & freezeId; verify breadcrumbs on header.
  await page.getByTestId(`popout-tree-node-${livePopA}`).first().click();
  await expect.poll(() => getState(page, s =>
    s.panels.filter((p: any) => p.contentType === 'dataset' && !p.collapsed).map((p: any) => p.datasetId).sort(),
  ), { timeout: 30_000 }).toEqual([livePopA, livePopB].sort());
  await expect(page.getByTestId(`dataset-header-${livePopA}`).getByTestId('panel-header-breadcrumbs')).toBeVisible();

  // Back button restores previous view.
  await page.getByTestId('popout-tree-back').click();
  await expect.poll(() => page.evaluate((targetId: string) =>
    (window as any).__FIBERBROWSER_STORE__.getState().panels.some(
      (p: any) => p.contentType === 'dataset' && p.datasetId === targetId && !p.collapsed,
    ),
    freezeId,
  ), { timeout: 30_000 }).toBe(true);

  // Trim freezeId via Trim this -> verify freed stats banner -> Undo restores cleanly!
  await page.getByTestId(`popout-node-menu-${freezeId}`).first().click();
  await page.getByTestId(`popout-action-trim-this-${freezeId}`).click();
  await expect(page.getByTestId('popout-trim-stats')).toContainText('1 dataset');
  await page.getByTestId('popout-trim-confirm-button').click();
  await expect(page.getByTestId('popout-tree-trim-banner')).toBeVisible({ timeout: 15_000 });
  await page.getByTestId('popout-trim-banner-undo').click();
  await expect(page.getByTestId(`popout-tree-node-${freezeId}`).first()).toBeVisible({ timeout: 30_000 });

  // Standalone tree export & check_only verification -> 0 missing reads on unchanged real BAMs.
  const exportedTree = await (await page.request.post(`${baseUrl}/api/popout_tree/export`, { data: {} })).json();
  expect(exportedTree.schema).toBe('fiberbrowser.popout_tree/1');
  const checkRes = await (await page.request.post(`${baseUrl}/api/popout_tree/import`, {
    data: { tree: exportedTree, check_only: true },
  })).json();
  expect(checkRes.success).toBe(true);
  expect(checkRes.total_missing_reads).toBe(0);
  recordTiming(section, 'popout_tree_ms', Date.now() - treeStart);
}

interface LocusSettleTracker {
  waitForFullSettle: (options?: { allowZeroRequests?: boolean }) => Promise<void>;
  dispose: () => void;
}

/**
 * Decode a `/api/reads/compact_all` response body from either FBR1 binary framing
 * (`FBR1` + uint32le header length + UTF-8 JSON header) or plain JSON.
 * Throws explicitly on truncated, unparseable, or structurally invalid payloads.
 */
async function decodeCompactAllBody(res: import('@playwright/test').Response): Promise<Record<string, any>> {
  const buf = await res.body();
  let parsed: any;
  if (buf.length >= 8 && buf.subarray(0, 4).toString('ascii') === 'FBR1') {
    const headerLen = buf.readUInt32LE(4);
    if (8 + headerLen > buf.length) {
      throw new Error(`Truncated FBR1 compact_all response (${buf.length} bytes, headerLen=${headerLen}) for ${res.url()}`);
    }
    parsed = JSON.parse(buf.subarray(8, 8 + headerLen).toString('utf8'));
  } else {
    parsed = JSON.parse(buf.toString('utf8'));
  }
  if (!parsed || typeof parsed !== 'object' || !parsed.datasets || typeof parsed.datasets !== 'object') {
    throw new Error(`compact_all response missing datasets map for ${res.url()}`);
  }
  return parsed;
}

/**
 * Track initial `/api/reads/compact_all` traffic for a locus so tests can wait
 * for the full working set (including every `background=true` completion paired
 * with a partial first paint) before measuring post-settle pan reuse.
 */
function trackLocusCompactAllSettle(page: Page, locus: Locus): LocusSettleTracker {
  let inflight = 0;
  let sawMatchingOk = false;
  const partialDatasets = new Set<string>();
  const bgDoneDatasets = new Set<string>();
  const errors: string[] = [];
  const pending = new Set<Request>();
  const bodyPromises: Promise<void>[] = [];

  const matchesLocus = (url: string) => {
    if (!url.includes('/api/reads/compact_all')) return false;
    try {
      const sp = new URL(url).searchParams;
      return sp.get('chrom') === locus.chrom
        && Number(sp.get('start')) === locus.start
        && Number(sp.get('end')) === locus.end;
    } catch {
      return false;
    }
  };
  const onReq = (req: Request) => {
    if (!matchesLocus(req.url())) return;
    pending.add(req);
    inflight++;
  };
  const onResp = (res: import('@playwright/test').Response) => {
    const req = res.request();
    if (!pending.delete(req)) return;
    const p = (async () => {
      try {
        const sp = new URL(req.url()).searchParams;
        const isBg = sp.get('background') === 'true';
        if (!res.ok()) {
          errors.push(`Initial locus compact_all returned HTTP ${res.status()} for ${req.url()}`);
          return;
        }
        const payload = await decodeCompactAllBody(res);
        const entries = Object.entries(payload.datasets as Record<string, any>);
        if (entries.length === 0) {
          errors.push(`Initial locus compact_all returned 0 datasets for ${req.url()}`);
          return;
        }
        sawMatchingOk = true;
        for (const [did, entry] of entries) {
          if (entry?.first_paint?.partial) {
            partialDatasets.add(did);
          } else if (isBg) {
            bgDoneDatasets.add(did);
          }
        }
      } catch (err: any) {
        errors.push(`Initial locus compact_all decode error: ${err?.message ?? String(err)}`);
      } finally {
        inflight = Math.max(0, inflight - 1);
      }
    })();
    bodyPromises.push(p);
  };
  const onFail = (req: Request) => {
    if (!pending.delete(req)) return;
    const failure = req.failure()?.errorText || 'unknown error';
    errors.push(`Initial locus compact_all request failed (${failure}) for ${req.url()}`);
    inflight = Math.max(0, inflight - 1);
  };
  page.on('request', onReq);
  page.on('response', onResp);
  page.on('requestfailed', onFail);
  return {
    waitForFullSettle: async (options = {}) => {
      const allowZero = Boolean(options.allowZeroRequests);
      await expect.poll(
        () => inflight === 0 && (
          errors.length > 0
          || ((allowZero || sawMatchingOk) && [...partialDatasets].every(d => bgDoneDatasets.has(d)))
        ),
        { timeout: 120_000, message: 'Initial locus compact_all full working set did not settle in time' },
      ).toBe(true);
      await Promise.all(bodyPromises);
      expect(errors, `Initial locus compact_all errors: ${errors.join('; ')}`).toEqual([]);
      if (!allowZero) {
        expect(sawMatchingOk, 'Expected at least one successful compact_all response for the initial locus').toBe(true);
      }
      const unfinishedPartials = [...partialDatasets].filter(d => !bgDoneDatasets.has(d));
      expect(
        unfinishedPartials,
        `Partial first_paint datasets did not complete background=true full load: ${unfinishedPartials.join(', ')}`,
      ).toEqual([]);
    },
    dispose: () => {
      page.off('request', onReq);
      page.off('response', onResp);
      page.off('requestfailed', onFail);
    },
  };
}

function buildSmallPanTargets(locus: Locus, chromLen: number | null): Array<{ label: string; start: number; end: number; stepPct: number }> {
  const width = locus.end - locus.start;
  const maxStart = chromLen !== null && chromLen > width ? chromLen - width : null;
  // Choose 5 distinct non-revisited targets with every successive delta strictly in [5%, 20%]
  // while staying within +/-20% of locus.start (well inside any 1.5x-3x cached window).
  const centeredFractions = [0.08, 0.20, 0.05, -0.10, -0.20];
  const rightOnlyFractions = [0.08, 0.20, 0.32, 0.18, 0.06];
  const leftOnlyFractions = [-0.08, -0.20, -0.32, -0.18, -0.06];
  let fracs = centeredFractions;
  if (locus.start - Math.round(width * 0.20) < 0) {
    fracs = rightOnlyFractions;
  } else if (maxStart !== null && locus.start + Math.round(width * 0.20) > maxStart) {
    fracs = leftOnlyFractions;
  }
  const seen = new Set<number>([locus.start]);
  let prev = locus.start;
  return fracs.map((f, idx) => {
    let targetStart = locus.start + Math.round(width * f);
    if (targetStart < 0) targetStart = 0;
    if (maxStart !== null && targetStart > maxStart) targetStart = maxStart;
    const stepBp = targetStart - prev;
    const stepPct = Math.round((stepBp / width) * 100);
    expect(seen.has(targetStart), `Pan target #${idx + 1} (${targetStart}) must be distinct from previous viewports`).toBe(false);
    expect(Math.abs(stepBp) / width, `Pan #${idx + 1} successive delta ${stepPct}% outside [5%, 20%]`).toBeGreaterThanOrEqual(0.05 - 1e-6);
    expect(Math.abs(stepBp) / width, `Pan #${idx + 1} successive delta ${stepPct}% outside [5%, 20%]`).toBeLessThanOrEqual(0.20 + 1e-6);
    seen.add(targetStart);
    prev = targetStart;
    return {
      label: `pan_${idx + 1}_${stepPct >= 0 ? '+' : ''}${stepPct}pct`,
      start: targetStart,
      end: targetStart + width,
      stepPct,
    };
  });
}

/**
 * Budget gate: 5 distinct small pans (each successive step 5-20% of viewport width)
 * after initial settle must trigger 0 full `compact_all` reloads (verified from decoded
 * FBR1/JSON headers for every dataset) and each pan must settle in < SMALL_PAN_BUDGET_MS (2 s).
 * Restores the viewport to `locus` afterwards.
 */
async function verifySmallPansWithoutReload(
  page: Page,
  locus: Locus,
  section: string,
  requireAllDisplayed: boolean,
): Promise<void> {
  const chromLen = await getState(page, s => {
    const sizes = s.chromSizes ?? s.genomeChroms ?? s.chromLengths ?? null;
    if (sizes && typeof sizes === 'object') {
      const val = Number(sizes[locus.chrom]);
      if (Number.isFinite(val) && val > 0) return val;
    }
    return null;
  });
  const targets = buildSmallPanTargets(locus, chromLen);

  let inflightCompactAll = 0;
  let activePan: { label: string; start: number; end: number } | null = null;
  let panMatchedResponses = 0;
  const pendingReqs = new Set<Request>();
  const bodyPromises: Promise<void>[] = [];
  const reloadReasons: string[] = [];
  const compactAllResponses: Array<{
    url: string;
    background: boolean;
    datasets: string[];
    partials: string[];
    broadLoads: string[];
    missingCacheHit: string[];
  }> = [];

  const onReq = (req: Request) => {
    if (!req.url().includes('/api/reads/compact_all')) return;
    pendingReqs.add(req);
    inflightCompactAll++;
  };
  const onResp = (res: import('@playwright/test').Response) => {
    const req = res.request();
    if (!pendingReqs.delete(req)) return;
    const expected = activePan;
    const p = (async () => {
      try {
        const sp = new URL(req.url()).searchParams;
        const isBg = sp.get('background') === 'true';
        const reqChrom = sp.get('chrom');
        const reqStart = Number(sp.get('start'));
        const reqEnd = Number(sp.get('end'));
        const requestedIds = (sp.get('dataset_ids') || '').split(',').map(s => s.trim()).filter(Boolean);
        const partials: string[] = [];
        const broadLoads: string[] = [];
        const missingCacheHit: string[] = [];

        if (isBg) {
          reloadReasons.push(`background=true compact_all request (${reqStart}-${reqEnd})`);
        }
        if (!res.ok()) {
          reloadReasons.push(`compact_all HTTP ${res.status()} at ${reqStart}-${reqEnd}`);
          return;
        }
        if (expected && (reqChrom !== locus.chrom || reqStart !== expected.start || reqEnd !== expected.end)) {
          reloadReasons.push(`unexpected compact_all viewport ${reqChrom}:${reqStart}-${reqEnd} during ${expected.label} (${locus.chrom}:${expected.start}-${expected.end})`);
        }
        const payload = await decodeCompactAllBody(res);
        const datasetEntries = Object.entries(payload.datasets as Record<string, any>);
        if (datasetEntries.length === 0) {
          reloadReasons.push(`empty datasets in compact_all response at ${reqStart}-${reqEnd}`);
        }
        for (const reqId of requestedIds) {
          if (!(reqId in payload.datasets)) {
            reloadReasons.push(`requested dataset ${reqId} missing from compact_all response at ${reqStart}-${reqEnd}`);
          }
        }
        for (const [did, entry] of datasetEntries) {
          if (entry?.first_paint?.partial) {
            partials.push(did);
            reloadReasons.push(`partial first_paint for ${did} at ${reqStart}-${reqEnd}`);
          }
          const timings = entry?.server_timings ?? {};
          if (Number(timings.broad_load_ms ?? 0) > 0 || Number(timings.direct_load_ms ?? 0) > 0) {
            broadLoads.push(did);
            reloadReasons.push(`full decode for ${did} at ${reqStart}-${reqEnd} (${JSON.stringify(timings)})`);
          }
          const isCached = Number(timings.broad_cache_hit ?? 0) === 1
            || Number(timings.client_region_hit ?? 0) === 1
            || Number(timings.client_exact_hit ?? 0) === 1;
          if (!isCached) {
            missingCacheHit.push(did);
            reloadReasons.push(`missing cache hit for ${did} at ${reqStart}-${reqEnd} (${JSON.stringify(timings)})`);
          }
        }
        if (expected && reqChrom === locus.chrom && reqStart === expected.start && reqEnd === expected.end) {
          panMatchedResponses++;
        }
        compactAllResponses.push({
          url: req.url(),
          background: isBg,
          datasets: datasetEntries.map(([did]) => did),
          partials,
          broadLoads,
          missingCacheHit,
        });
      } catch (err: any) {
        reloadReasons.push(`compact_all response decode failed: ${err?.message ?? String(err)}`);
      } finally {
        inflightCompactAll = Math.max(0, inflightCompactAll - 1);
      }
    })();
    bodyPromises.push(p);
  };
  const onFail = (req: Request) => {
    if (!pendingReqs.delete(req)) return;
    reloadReasons.push(`compact_all request failed (${req.failure()?.errorText || 'unknown'}) for ${req.url()}`);
    inflightCompactAll = Math.max(0, inflightCompactAll - 1);
  };

  page.on('request', onReq);
  page.on('response', onResp);
  page.on('requestfailed', onFail);

  const panTimings: Array<{ label: string; start: number; end: number; stepPct: number; ms: number; responses: number }> = [];
  try {
    for (const target of targets) {
      activePan = { label: target.label, start: target.start, end: target.end };
      panMatchedResponses = 0;
      const t0 = Date.now();
      await page.evaluate((r: Locus) => {
        (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
      }, { chrom: locus.chrom, start: target.start, end: target.end });
      await expect.poll(
        async () => {
          const settledInStore = await page.evaluate(({ r, allDisplayed }: { r: Locus; allDisplayed: boolean }) => {
            const st = (window as any).__FIBERBROWSER_STORE__?.getState();
            if (!st) return false;
            if (st.chrom !== r.chrom || st.start !== r.start || st.end !== r.end) return false;
            const statuses = Object.values(st.readTrackStatus ?? {}) as any[];
            if (statuses.length < 2) return false;
            const settled = statuses.every(t => t && !t.loading && !t.stale && !t.fetchFailed
              && t.chrom === r.chrom && t.start === r.start && t.end === r.end);
            if (!settled) return false;
            return allDisplayed ? statuses.every(t => t.displayed > 0) : statuses.some(t => t.displayed > 0);
          }, { r: { chrom: locus.chrom, start: target.start, end: target.end }, allDisplayed: requireAllDisplayed });
          return settledInStore && inflightCompactAll === 0;
        },
        { timeout: 15_000, intervals: [25, 50, 100] },
      ).toBe(true);
      await Promise.all(bodyPromises);
      const elapsedMs = Date.now() - t0;
      const settledCoords = await getState(page, s => ({ chrom: s.chrom, start: s.start, end: s.end }));
      expect(settledCoords).toEqual({ chrom: locus.chrom, start: target.start, end: target.end });
      expect(
        panMatchedResponses,
        `${section} ${target.label} (${locus.chrom}:${target.start}-${target.end}) did not observe a verified compact_all response`,
      ).toBeGreaterThan(0);
      panTimings.push({
        label: target.label,
        start: target.start,
        end: target.end,
        stepPct: target.stepPct,
        ms: elapsedMs,
        responses: panMatchedResponses,
      });
      expect(
        elapsedMs,
        `${section} ${target.label} (${locus.chrom}:${target.start}-${target.end}) settled in ${elapsedMs} ms (budget < ${SMALL_PAN_BUDGET_MS} ms)`,
      ).toBeLessThan(SMALL_PAN_BUDGET_MS);
    }
    await Promise.all(bodyPromises);
    expect(
      reloadReasons,
      `${section} small pans triggered full compact_all reloads: ${reloadReasons.join('; ')}`,
    ).toEqual([]);
  } finally {
    activePan = null;
    page.off('request', onReq);
    page.off('response', onResp);
    page.off('requestfailed', onFail);
  }

  recordTiming(section, 'small_pans', {
    count: panTimings.length,
    full_reloads: reloadReasons.length,
    compact_all_responses: compactAllResponses.length,
    max_ms: Math.max(...panTimings.map(p => p.ms)),
    pans: panTimings,
  });

  // Return cleanly to LOCUS (exact client revisit) before downstream scan/clustering steps.
  await page.evaluate((r: Locus) => {
    (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
  }, locus);
  await expect.poll(
    () => page.evaluate(({ r, allDisplayed }: { r: Locus; allDisplayed: boolean }) => {
      const st = (window as any).__FIBERBROWSER_STORE__?.getState();
      if (!st) return false;
      const statuses = Object.values(st.readTrackStatus ?? {}) as any[];
      return statuses.length >= 2
        && statuses.every(t => t && !t.loading && !t.stale && !t.fetchFailed
          && t.chrom === r.chrom && t.start === r.start && t.end === r.end)
        && (allDisplayed ? statuses.every(t => t.displayed > 0) : statuses.some(t => t.displayed > 0));
    }, { r: locus, allDisplayed: requireAllDisplayed }),
    { timeout: 15_000, intervals: [25, 50, 100] },
  ).toBe(true);
}

test.describe('owner-scale real-data smoke gate (local only)', () => {
  test.skip(!REALDATA_ENV_CONFIGURED, 'Set FIBERBROWSER_REALDATA_BAM_A, _B, _GENOME_DIR, and _LOCUS to run the local real-data smoke gate.');

  test('startup <2s status, progress <1s, auto-jump, scan peaks, co-cluster <30s, refill, and pop-out on BAM A + BAM B', async ({ page }) => {
    assertValidRealdataConfig();
    test.setTimeout(480_000);
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));

    const scratch = makeScratchHomeWithGenomes(GENOME_DIR);
    const port = await pickRandomPort();
    const srv = await startServer(null, port, {
      noTestFasta: true,
      extraArgs: ['--dataset', `${BAM_A}:${LABEL_A}`, '--dataset', `${BAM_B}:${LABEL_B}`],
      env: {
        HOME: scratch.home,
        FIBERBROWSER_CHECKPOINT_DIR: scratch.checkpointDir,
        HTTPS_PROXY: 'http://127.0.0.1:9',
        HTTP_PROXY: 'http://127.0.0.1:9',
        https_proxy: 'http://127.0.0.1:9',
        http_proxy: 'http://127.0.0.1:9',
        NO_PROXY: '127.0.0.1,localhost',
        no_proxy: '127.0.0.1,localhost',
      },
    });

    try {
      const startup = await bootAndMeasureStartup(page, srv.baseUrl, 2);
      recordTiming('owner_pair', 'startup', startup);

      // Navigate to LOCUS and wait for settled read status at the target viewport with visible progress.
      const ownerSettleTracker = trackLocusCompactAllSettle(page, LOCUS!);
      let locusLoad: { result: void; elapsedMs: number; progressDelayMs: number | null };
      try {
        locusLoad = await watchPendingWithProgress(page, 'navigate to target locus', async () => {
          await page.evaluate((r: Locus) => {
            (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
          }, LOCUS!);
          await expect.poll(
            () => page.evaluate((r: Locus) => {
              const st = (window as any).__FIBERBROWSER_STORE__?.getState();
              if (!st) return false;
              const statuses = Object.values(st.readTrackStatus ?? {}) as any[];
              return statuses.length >= 2
                && statuses.every(t => t && !t.loading && !t.stale && !t.fetchFailed
                  && t.chrom === r.chrom && t.start === r.start && t.end === r.end)
                && statuses.some(t => t.displayed > 0);
            }, LOCUS!),
            { timeout: 120_000 },
          ).toBe(true);
        });
        await ownerSettleTracker.waitForFullSettle();
      } finally {
        ownerSettleTracker.dispose();
      }
      recordTiming('owner_pair', 'locus_load_ms', locusLoad.elapsedMs);
      recordTiming('owner_pair', 'locus_load_progress_delay_ms', locusLoad.progressDelayMs);

      await verifySmallPansWithoutReload(page, LOCUS!, 'owner_pair', false);

      // Scan peaks via the real UI button -> HTTP 200 OK with peaks > 0.
      const scanRes = await watchPendingWithProgress(page, 'scan peaks', async () => {
        const respPromise = page.waitForResponse(
          r => r.url().includes('/api/scan_peaks') && r.request().method() === 'POST',
          { timeout: 60_000 },
        );
        const scanBtn = page.locator('[data-copilot-anchor="scan-peaks-button"]').first();
        if (!(await scanBtn.isVisible())) {
          await page.getByTestId('toolbar-group-toggle-cluster').first().click();
        }
        await expect(scanBtn).toBeVisible({ timeout: 10_000 });
        await scanBtn.click();
        const resp = await respPromise;
        expect(resp.ok(), `scan_peaks failed with ${resp.status()}`).toBe(true);
        const json = await resp.json();
        expect((json.peaks ?? []).length).toBeGreaterThan(0);
        return json;
      });
      recordTiming('owner_pair', 'scan_peaks_ms', scanRes.elapsedMs);
      recordTiming('owner_pair', 'scan_peaks_count', (scanRes.result.peaks ?? []).length);

      // Select scanned peaks and co-cluster both panels -> track BOTH preview (< 30 s budget) AND full refinement (200 OK).
      await page.evaluate(() => {
        const store = (window as any).__FIBERBROWSER_STORE__;
        const st = store.getState();
        const panels = st.panels.filter((p: any) => p.contentType === 'dataset' && p.datasetId);
        const firstRuleId = Object.keys(st.peaksByRule ?? {}).find(k => (st.peaksByRule[k] ?? []).length > 0);
        const rulePeaks = firstRuleId ? st.peaksByRule[firstRuleId] : [];
        const pickIdx = rulePeaks.slice(0, Math.min(3, rulePeaks.length)).map((p: any, i: number) => p.index ?? i);
        store.setState({
          selectedDatasets: new Set(panels.map((p: any) => p.id)),
          clusterPreparationCount: 5000,
          clusterMethod: 'kmeans',
          clusterK: 4,
          selectedPeaks: new Set(pickIdx),
        });
      });

      const clusterStartedAt = Date.now();
      let fullClusterMs: number | null = null;
      const fullClusterPromise = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => { page.off('response', onResp); reject(new Error('Full cluster_all refinement timed out')); }, 150_000);
        const onResp = (res: import('@playwright/test').Response) => {
          if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
          if (!res.ok()) { clearTimeout(timer); page.off('response', onResp); reject(new Error(`cluster_all failed with HTTP ${res.status()}`)); return; }
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          const isPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
          if (!isPreview) {
            fullClusterMs = Date.now() - clusterStartedAt;
            clearTimeout(timer);
            page.off('response', onResp);
            resolve();
          }
        };
        page.on('response', onResp);
      });

      const clusterRes = await watchPendingWithProgress(page, 'co-cluster both panels', async () => {
        const respPromise = page.waitForResponse(
          r => r.url().includes('/api/cluster_all') && r.request().method() === 'POST',
          { timeout: CLUSTER_BUDGET_MS + 15_000 },
        );
        await page.getByTestId('cluster-run-button').click();
        const resp = await respPromise;
        expect(resp.ok(), `cluster_all failed with ${resp.status()}`).toBe(true);
        return resp.json();
      }, { requireProgressIfPendingMs: 350 });
      expect(
        clusterRes.elapsedMs,
        `Co-clustering preview took ${clusterRes.elapsedMs} ms (budget < ${CLUSTER_BUDGET_MS} ms)`,
      ).toBeLessThan(CLUSTER_BUDGET_MS);
      await fullClusterPromise;
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 120_000 }).toBe(0);
      await expect(page.locator('[data-testid="analysis-progress"]')).toHaveCount(0, { timeout: 30_000 });
      await expect.poll(
        () => page.evaluate(() => {
          const s = (window as any).__FIBERBROWSER_STORE__.getState();
          return s.datasets.every((d: any) =>
            (s.clusterPreparationSamples?.[d.id]?.method ?? null) !== 'displayed_reads_v1',
          );
        }),
        { timeout: 30_000, message: 'Full refinement must finish committing before refill' },
      ).toBe(true);
      recordTiming('owner_pair', 'cluster_preview_ms', clusterRes.elapsedMs);
      recordTiming('owner_pair', 'cluster_full_ms', fullClusterMs);
      recordTiming('owner_pair', 'cluster_progress_delay_ms', clusterRes.progressDelayMs);

      // Check how many of the two panels have cluster assignments at LOCUS, then trigger a REAL published refill.
      const assignedPerPanel = await getState(page, s =>
        s.datasets.map((d: any) => ({
          id: d.id as string,
          label: d.label as string,
          count: Object.keys(s.clusterAssignments[d.id] ?? {}).length,
        })),
      );
      recordTiming('owner_pair', 'assigned_counts_at_locus', {
        dataset_a: assignedPerPanel[0]?.count ?? 0,
        dataset_b: assignedPerPanel[1]?.count ?? 0,
      });

      const coveredIds = assignedPerPanel.filter((d: { count: number }) => d.count > 0).map((d: { id: string }) => d.id);
      const publishedRefill = await verifyPublishedRefill(page, coveredIds);
      recordTiming('owner_pair', 'refill_published_ms', publishedRefill.elapsedMs);

      const bothCovered = assignedPerPanel.length >= 2 && assignedPerPanel.every((d: { count: number }) => d.count > 0);
      if (bothCovered) {
        await runFullLinkedPopoutWorkflow(
          page, srv.baseUrl, LOCUS!, LABEL_A, LABEL_B, 'owner_pair', publishedRefill.countsByDataset,
        );
      } else {
        // When BAM_A and BAM_B cover disjoint loci, verify pop-out on the covered dataset at LOCUS
        // and verify BAM_B at LOCUS_B (if provided) so both real owner BAMs are exercised end-to-end.
        const covered = assignedPerPanel.find((d: { count: number }) => d.count > 0)!;
        expect(covered).toBeTruthy();
        await openPopoutPickerFromToolbar(page);
        const cids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
          els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
        );
        for (const cid of cids) {
          await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === cids[0]);
        }
        const popSingle = await watchPendingWithProgress(page, 'single-dataset pop-out', async () => {
          const respPromise = page.waitForResponse(
            r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST',
            { timeout: 120_000 },
          );
          await page.getByTestId('popout-confirm-button').click();
          const resp = await respPromise;
          expect(resp.ok()).toBe(true);
          await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });
          return resp;
        });
        recordTiming('owner_pair', 'popout_single_ms', popSingle.elapsedMs);
        expect(
          popSingle.elapsedMs,
          `Single-dataset pop-out took ${popSingle.elapsedMs} ms after refill was available (budget < ${POPOUT_AFTER_REFILL_BUDGET_MS} ms)`,
        ).toBeLessThan(POPOUT_AFTER_REFILL_BUDGET_MS);

        if (LOCUS_B) {
          const bStart = Date.now();
          const dsBId = await page.evaluate(({ r, label }: { r: Locus; label: string }) => {
            const store = (window as any).__FIBERBROWSER_STORE__;
            const st = store.getState();
            const dsB = st.datasets.find((d: any) => !d.read_pool && d.label === label)
              ?? st.datasets.find((d: any) => !d.read_pool && d.id !== st.datasets[0]?.id);
            const panelB = st.panels.find((p: any) => p.contentType === 'dataset' && p.datasetId === dsB?.id);
            if (panelB) {
              store.setState({ selectedDatasets: new Set([panelB.id]) });
            }
            st.setViewport(r.chrom, r.start, r.end);
            return (panelB?.stateKey ?? panelB?.datasetId ?? dsB?.id ?? '') as string;
          }, { r: LOCUS_B, label: LABEL_B });
          await expect.poll(
            () => page.evaluate(({ r, key }: { r: Locus; key: string }) => {
              const st = (window as any).__FIBERBROWSER_STORE__?.getState();
              const t = st?.readTrackStatus?.[key];
              return Boolean(t && !t.loading && !t.stale && !t.fetchFailed
                && t.chrom === r.chrom && t.start === r.start && t.end === r.end && t.displayed > 0);
            }, { r: LOCUS_B, key: dsBId }),
            { timeout: 120_000 },
          ).toBe(true);
          recordTiming('owner_pair', 'locus_b_load_ms', Date.now() - bStart);

          const scanB = await watchPendingWithProgress(page, 'scan peaks at locus B', async () => {
            const respPromise = page.waitForResponse(
              r => r.url().includes('/api/scan_peaks') && r.request().method() === 'POST',
              { timeout: 60_000 },
            );
            const scanBtn = page.locator('[data-copilot-anchor="scan-peaks-button"]').first();
            await expect(scanBtn).toBeVisible({ timeout: 10_000 });
            await scanBtn.click();
            const resp = await respPromise;
            expect(resp.ok()).toBe(true);
            return resp.json();
          });
          expect((scanB.result.peaks ?? []).length).toBeGreaterThan(0);
          recordTiming('owner_pair', 'locus_b_scan_peaks_ms', scanB.elapsedMs);
        }
      }
      expect(errors).toEqual([]);
    } finally {
      await stopServer(srv);
      scratch.cleanup();
    }
  });

  test('linked two-panel real-data pop-out, TF co-cluster, Plots, Quantify, Follow vs Freeze, and session reopen', async ({ page }) => {
    test.skip(!RAW_BAM_B_CO, 'FIBERBROWSER_REALDATA_BAM_B_CO not set (covered in Test 1 when BAM_A and BAM_B overlap LOCUS).');
    assertValidRealdataConfig();
    expect(BAM_B_CO && existsSync(BAM_B_CO), `FIBERBROWSER_REALDATA_BAM_B_CO missing or unreadable: ${RAW_BAM_B_CO}`).toBe(true);
    test.setTimeout(600_000);
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));

    const scratch = makeScratchHomeWithGenomes(GENOME_DIR);
    const port = await pickRandomPort();
    const srv = await startServer(null, port, {
      noTestFasta: true,
      extraArgs: ['--dataset', `${BAM_A}:${LABEL_A}`, '--dataset', `${BAM_B_CO}:${LABEL_B_CO}`],
      env: {
        HOME: scratch.home,
        FIBERBROWSER_CHECKPOINT_DIR: scratch.checkpointDir,
        HTTPS_PROXY: 'http://127.0.0.1:9',
        HTTP_PROXY: 'http://127.0.0.1:9',
        https_proxy: 'http://127.0.0.1:9',
        http_proxy: 'http://127.0.0.1:9',
        NO_PROXY: '127.0.0.1,localhost',
        no_proxy: '127.0.0.1,localhost',
      },
    });

    try {
      const startup = await bootAndMeasureStartup(page, srv.baseUrl, 2);
      recordTiming('linked_pair', 'startup', startup);

      // Navigate to LOCUS and wait for BOTH panels to settle with reads at LOCUS.
      const linkedSettleTracker = trackLocusCompactAllSettle(page, LOCUS!);
      let locusLoad: { result: void; elapsedMs: number; progressDelayMs: number | null };
      try {
        locusLoad = await watchPendingWithProgress(page, 'navigate linked pair to locus', async () => {
          await page.evaluate((r: Locus) => {
            (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
          }, LOCUS!);
          await expect.poll(
            () => page.evaluate((r: Locus) => {
              const st = (window as any).__FIBERBROWSER_STORE__?.getState();
              if (!st) return false;
              const statuses = Object.values(st.readTrackStatus ?? {}) as any[];
              return statuses.length >= 2
                && statuses.every(t => t && !t.loading && !t.stale && !t.fetchFailed
                  && t.chrom === r.chrom && t.start === r.start && t.end === r.end && t.displayed > 0);
            }, LOCUS!),
            { timeout: 120_000 },
          ).toBe(true);
        });
        await linkedSettleTracker.waitForFullSettle();
      } finally {
        linkedSettleTracker.dispose();
      }
      recordTiming('linked_pair', 'locus_load_ms', locusLoad.elapsedMs);

      await verifySmallPansWithoutReload(page, LOCUS!, 'linked_pair', true);

      // Scan peaks OK.
      const scanRes = await watchPendingWithProgress(page, 'linked scan peaks', async () => {
        const respPromise = page.waitForResponse(
          r => r.url().includes('/api/scan_peaks') && r.request().method() === 'POST',
          { timeout: 60_000 },
        );
        const scanBtn = page.locator('[data-copilot-anchor="scan-peaks-button"]').first();
        if (!(await scanBtn.isVisible())) {
          await page.getByTestId('toolbar-group-toggle-cluster').first().click();
        }
        await scanBtn.click();
        const resp = await respPromise;
        expect(resp.ok()).toBe(true);
        return resp.json();
      });
      expect((scanRes.result.peaks ?? []).length).toBeGreaterThan(0);
      recordTiming('linked_pair', 'scan_peaks_ms', scanRes.elapsedMs);

      // Co-cluster BOTH linked panels: track preview (< 30 s budget) + full refinement (200 OK) + real published refill.
      await page.evaluate(() => {
        const store = (window as any).__FIBERBROWSER_STORE__;
        const st = store.getState();
        const panels = st.panels.filter((p: any) => p.contentType === 'dataset' && p.datasetId);
        const firstRuleId = Object.keys(st.peaksByRule ?? {}).find(k => (st.peaksByRule[k] ?? []).length > 0);
        const rulePeaks = firstRuleId ? st.peaksByRule[firstRuleId] : [];
        const pickIdx = rulePeaks.slice(0, Math.min(3, rulePeaks.length)).map((p: any, i: number) => p.index ?? i);
        store.setState({
          selectedDatasets: new Set(panels.map((p: any) => p.id)),
          clusterPreparationCount: 5000,
          clusterMethod: 'kmeans',
          clusterK: 4,
          selectedPeaks: new Set(pickIdx),
        });
      });

      const clusterStartedAt = Date.now();
      let fullClusterMs: number | null = null;
      const fullClusterPromise = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => { page.off('response', onResp); reject(new Error('Linked full cluster_all refinement timed out')); }, 150_000);
        const onResp = (res: import('@playwright/test').Response) => {
          if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
          if (!res.ok()) { clearTimeout(timer); page.off('response', onResp); reject(new Error(`Linked cluster_all failed with HTTP ${res.status()}`)); return; }
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          const isPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
          if (!isPreview) {
            fullClusterMs = Date.now() - clusterStartedAt;
            clearTimeout(timer);
            page.off('response', onResp);
            resolve();
          }
        };
        page.on('response', onResp);
      });

      const clusterRes = await watchPendingWithProgress(page, 'linked co-cluster', async () => {
        const respPromise = page.waitForResponse(
          r => r.url().includes('/api/cluster_all') && r.request().method() === 'POST',
          { timeout: CLUSTER_BUDGET_MS + 15_000 },
        );
        await page.getByTestId('cluster-run-button').click();
        const resp = await respPromise;
        expect(resp.ok()).toBe(true);
        return resp.json();
      }, { requireProgressIfPendingMs: 350 });
      expect(clusterRes.elapsedMs).toBeLessThan(CLUSTER_BUDGET_MS);

      // Wait for preview commit & active refinement indicator, then perform a benign pan inside the
      // loaded window DURING full refinement — must NOT cancel refinement!
      await expect.poll(
        () => page.locator('[data-testid="analysis-progress"]').textContent().catch(() => ''),
        { timeout: 15_000 },
      ).toMatch(/refining/i);
      await page.evaluate((r: Locus) => {
        const shift = Math.min(500, Math.floor((r.end - r.start) * 0.1));
        (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start + shift, r.end + shift);
      }, LOCUS!);

      await fullClusterPromise;
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 120_000 }).toBe(0);
      // Verify refinement completed and applied (not cancelled to preview-only displayed_reads_v1).
      await expect.poll(
        () => page.evaluate(() => {
          const s = (window as any).__FIBERBROWSER_STORE__.getState();
          return s.datasets.every((d: any) =>
            (s.clusterPreparationSamples?.[d.id]?.method ?? null) !== 'displayed_reads_v1'
            && Object.keys(s.clusterAssignments[d.id] ?? {}).length > 0,
          );
        }),
        { timeout: 30_000, message: 'Refinement must complete and replace displayed_reads_v1 after benign pan' },
      ).toBe(true);
      await expect(page.locator('[data-testid="analysis-progress"]')).toHaveCount(0, { timeout: 10_000 });
      const postRefinementMethods = await getState(page, s =>
        s.datasets.map((d: any) => ({
          id: d.id as string,
          method: s.clusterPreparationSamples?.[d.id]?.method ?? null,
          assigned: Object.keys(s.clusterAssignments[d.id] ?? {}).length,
        })),
      );
      for (const info of postRefinementMethods) {
        expect(info.method, `Dataset ${info.id} fell back to preview fit after benign pan during refinement`).not.toBe('displayed_reads_v1');
        expect(info.assigned, `Dataset ${info.id} must have full-fit assignments after benign pan`).toBeGreaterThan(0);
      }
      // Return to exact LOCUS (panning back keeps the completed full fit) before published refill & pop-out.
      await page.evaluate((r: Locus) => {
        (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
      }, LOCUS!);
      await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 120_000 }).toBe(0);

      recordTiming('linked_pair', 'cluster_preview_ms', clusterRes.elapsedMs);
      recordTiming('linked_pair', 'cluster_full_ms', fullClusterMs);
      recordTiming('linked_pair', 'cluster_progress_delay_ms', clusterRes.progressDelayMs);

      const linkedDatasetIds = await getState(page, s => s.datasets.map((d: any) => d.id as string));
      const publishedRefill = await verifyPublishedRefill(page, linkedDatasetIds);
      recordTiming('linked_pair', 'refill_published_ms', publishedRefill.elapsedMs);

      await runFullLinkedPopoutWorkflow(
        page, srv.baseUrl, LOCUS!, LABEL_A, LABEL_B_CO, 'linked_pair', publishedRefill.countsByDataset,
      );
      expect(errors).toEqual([]);
    } finally {
      await stopServer(srv);
      scratch.cleanup();
    }
  });
});
