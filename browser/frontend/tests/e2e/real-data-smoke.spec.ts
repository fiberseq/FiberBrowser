/**
 * Permanent local owner-scale real-data smoke gate (3.1.x — no 3.2 pop-out / minimized-bar steps).
 *
 * Skipped automatically unless all four required env vars are set:
 *   FIBERBROWSER_REALDATA_BAM_A       — path to real BAM A
 *   FIBERBROWSER_REALDATA_BAM_B       — path to real BAM B
 *   FIBERBROWSER_REALDATA_GENOME_DIR  — local genomes folder (symlinked into scratch HOME; never downloaded)
 *   FIBERBROWSER_REALDATA_LOCUS       — target locus chrom:start-end
 *
 * Optional env vars:
 *   FIBERBROWSER_REALDATA_LABEL_A     — display label for BAM A (default: BAM A stem)
 *   FIBERBROWSER_REALDATA_LABEL_B     — display label for BAM B (default: BAM B stem)
 *   FIBERBROWSER_REALDATA_GENOME      — genome id expected to load locally (default: dm6)
 *   FIBERBROWSER_REALDATA_LOCUS_B     — optional second locus covered by BAM B when A/B cover disjoint loci
 *   FIBERBROWSER_REALDATA_BAM_B_CO    — optional second BAM sharing coverage at LOCUS for two-panel co-clustering/Plots/Quantify
 *   FIBERBROWSER_REALDATA_LABEL_B_CO  — display label for BAM_B_CO
 *   FIBERBROWSER_REALDATA_TIMINGS_OUT — optional JSON path for structured timing output
 */
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmdirSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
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

function makeScratchHomeWithGenomes(genomeDir: string): { home: string; cleanup: () => void } {
  const scratchHome = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-home-'));
  const dotFh = path.join(scratchHome, '.fiberhmm');
  const genomesLink = path.join(dotFh, 'genomes');
  mkdirSync(dotFh, { recursive: true });
  symlinkSync(genomeDir, genomesLink);
  return {
    home: scratchHome,
    cleanup: () => {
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
  '[data-testid^="read-track-loading-overlay-"]',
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
async function verifyPublishedRefill(page: Page, expectedDatasetIds: string[]): Promise<number> {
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

  // Restore full cluster visibility (unfocus) before downstream checks.
  await page.evaluate((dsIds: string[]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    for (const dsId of dsIds) st.setClusterFocus(dsId, new Set());
  }, expectedDatasetIds);
  await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 60_000 }).toBe(0);
  return elapsedMs;
}

async function runCoCoveredAnalysisAndSessionChecks(
  page: Page,
  baseUrl: string,
  locus: Locus,
  section: string,
) {
  const datasets = await getState(page, s =>
    s.datasets.map((d: any) => ({ id: d.id as string, label: (d.label ?? d.id) as string })),
  );
  expect(datasets).toHaveLength(2);
  const [dsA, dsB] = datasets;

  // 1) Plots shows TWO dataset groups (Compare A - B enabled).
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

  // 2) Quantify shows TWO dataset groups (UI card + backend API).
  const quantStart = Date.now();
  await panelButton(page, 'quantify-window').first().click();
  const quantHost = page.getByTestId('quant-host-card');
  await expect(quantHost).toBeVisible({ timeout: 20_000 });
  await quantHost.getByTestId('quant-comparison').selectOption('datasets');
  await expect(quantHost).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
  await expect(quantHost).toContainText(dsA.label);
  await expect(quantHost).toContainText(dsB.label);
  const qApi = await page.request.post(`${baseUrl}/api/meta_locus/quantify?min_footprints=5`, {
    data: {
      region: `${locus.chrom}:${locus.start}-${locus.end}`,
      dataset_ids: [dsA.id, dsB.id],
      window_genomic: [locus.start, locus.end],
      min_footprints: 5,
      spec: { comparison: 'datasets', measures: ['layer:tf', 'layer:nuc'], readSource: 'fetch' },
    },
  });
  expect(qApi.ok()).toBe(true);
  const qJson = await qApi.json();
  expect((qJson.result?.groups ?? []).map((g: { id: string }) => g.id).sort()).toEqual([`ds:${dsA.id}`, `ds:${dsB.id}`].sort());
  recordTiming(section, 'quantify_two_groups_ms', Date.now() - quantStart);
  await page.getByTestId('analysis-panel-header-quantify-window').getByRole('button', { name: 'Close panel' }).click();
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow(null));

  // 3) Session v2.0 save & reopen restores datasets, viewport, and clusters cleanly.
  const sessStart = Date.now();
  const sessDir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-session-'));
  const sessionPath = path.join(sessDir, 'realdata-318-session.json');
  try {
    const savedAssignments = await getState(page, s =>
      Object.fromEntries(s.datasets.map((d: any) => [d.id, Object.keys(s.clusterAssignments[d.id] ?? {}).length])),
    );
    const dlPromise = page.waitForEvent('download');
    await page.getByTestId('save-session-button').click();
    await (await dlPromise).saveAs(sessionPath);
    const saved = JSON.parse(readFileSync(sessionPath, 'utf8'));
    expect(saved.version).toBe('2.0');
    expect((saved.datasets ?? []).length).toBe(2);

    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), undefined, { timeout: 30_000 });
    await page.route(/\/api\/pick_file(?:\?|$)/, route =>
      route.fulfill({ json: { success: true, path: sessionPath, paths: [sessionPath] } }),
    );
    const [imported] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST', { timeout: 120_000 }),
      page.getByTestId('load-file-button').click(),
    ]);
    expect(imported.ok()).toBe(true);
    await expect.poll(
      () => getState(page, s => ({
        n: s.datasets.length,
        chrom: s.chrom,
        start: s.start,
        end: s.end,
        assigned: Object.fromEntries(s.datasets.map((d: any) => [d.id, Object.keys(s.clusterAssignments[d.id] ?? {}).length])),
      })),
      { timeout: 60_000 },
    ).toEqual({ n: 2, chrom: locus.chrom, start: locus.start, end: locus.end, assigned: savedAssignments });
    recordTiming(section, 'session_roundtrip_ms', Date.now() - sessStart);
  } finally {
    try { unlinkSync(sessionPath); } catch { /* ignore */ }
    try { rmdirSync(sessDir); } catch { /* ignore */ }
  }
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

test.describe('owner-scale real-data smoke gate (3.1.x, local only)', () => {
  test.skip(!REALDATA_ENV_CONFIGURED, 'Set FIBERBROWSER_REALDATA_BAM_A, _B, _GENOME_DIR, and _LOCUS to run the local real-data smoke gate.');

  test('startup <2s status, progress <1s, auto-jump, scan peaks, co-cluster <30s, refill, and locus B on BAM A + BAM B', async ({ page }) => {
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
      let sawPreviewResponse = false;
      const fullClusterPromise = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => { page.off('response', onResp); reject(new Error('Full cluster_all refinement timed out')); }, 150_000);
        const onResp = (res: import('@playwright/test').Response) => {
          if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
          if (!res.ok()) { clearTimeout(timer); page.off('response', onResp); reject(new Error(`cluster_all failed with HTTP ${res.status()}`)); return; }
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          const isPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
          if (isPreview) {
            sawPreviewResponse = true;
          } else {
            void res.json().then(json => {
              if (!json || typeof json.results !== 'object') {
                clearTimeout(timer); page.off('response', onResp); reject(new Error('Full cluster_all missing results')); return;
              }
              fullClusterMs = Date.now() - clusterStartedAt;
              clearTimeout(timer);
              page.off('response', onResp);
              resolve();
            }, err => { clearTimeout(timer); page.off('response', onResp); reject(err); });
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
      }, { requireProgressIfPendingMs: 750 });
      expect(
        clusterRes.elapsedMs,
        `Co-clustering preview took ${clusterRes.elapsedMs} ms (budget < ${CLUSTER_BUDGET_MS} ms)`,
      ).toBeLessThan(CLUSTER_BUDGET_MS);
      await fullClusterPromise;
      expect(sawPreviewResponse, 'Expected display preview cluster_all before full refinement').toBe(true);
      await expect.poll(
        () => getState(page, s => Object.values(s.clusterAssignments ?? {}).some((m: any) => Object.keys(m ?? {}).length > 0)),
        { timeout: 60_000 },
      ).toBe(true);
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 120_000 }).toBe(0);
      recordTiming('owner_pair', 'cluster_preview_ms', clusterRes.elapsedMs);
      recordTiming('owner_pair', 'cluster_full_ms', fullClusterMs);
      recordTiming('owner_pair', 'cluster_progress_delay_ms', clusterRes.progressDelayMs);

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
      const publishedRefillMs = await verifyPublishedRefill(page, coveredIds);
      recordTiming('owner_pair', 'refill_published_ms', publishedRefillMs);

      // Verify BAM_B at LOCUS_B (if provided) so both disjoint real BAMs are exercised end-to-end (including SV summary + peak scan).
      if (LOCUS_B) {
        const bStart = Date.now();
        const dsBId = await page.evaluate(({ r, label }: { r: Locus; label: string }) => {
          const store = (window as any).__FIBERBROWSER_STORE__;
          const st = store.getState();
          const dsB = st.datasets.find((d: any) => d.label === label)
            ?? st.datasets.find((d: any) => d.id !== st.datasets[0]?.id);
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
        recordTiming('owner_pair', 'locus_b_scan_peaks_count', (scanB.result.peaks ?? []).length);
      }

      // Check GET /api/activity is fast and reports empty activities once idle.
      const actT0 = Date.now();
      const actRes = await page.request.get(`${srv.baseUrl}/api/activity`);
      const actMs = Date.now() - actT0;
      expect(actRes.ok()).toBe(true);
      expect(actMs, `GET /api/activity took ${actMs} ms while idle`).toBeLessThan(500);
      const actJson = await actRes.json();
      expect(Array.isArray(actJson.activities)).toBe(true);
      expect(actJson.activities).toEqual([]);
      expect(typeof actJson.rev).toBe('number');
      expect(typeof actJson.server_id).toBe('string');
      recordTiming('owner_pair', 'activity_idle_ms', actMs);
      expect(errors).toEqual([]);
    } finally {
      await stopServer(srv);
      scratch.cleanup();
    }
  });

  test('co-covered two-panel real-data startup, co-cluster, refill, Plots, Quantify, and session reopen', async ({ page }) => {
    test.skip(!RAW_BAM_B_CO, 'FIBERBROWSER_REALDATA_BAM_B_CO not set.');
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

      const linkedSettleTracker = trackLocusCompactAllSettle(page, LOCUS!);
      let locusLoad: { result: void; elapsedMs: number; progressDelayMs: number | null };
      try {
        locusLoad = await watchPendingWithProgress(page, 'navigate co-covered pair to locus', async () => {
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

      const scanRes = await watchPendingWithProgress(page, 'co-covered scan peaks', async () => {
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
      let sawPreviewResponse = false;
      const fullClusterPromise = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => { page.off('response', onResp); reject(new Error('Co-covered full cluster_all refinement timed out')); }, 150_000);
        const onResp = (res: import('@playwright/test').Response) => {
          if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
          if (!res.ok()) { clearTimeout(timer); page.off('response', onResp); reject(new Error(`Co-covered cluster_all failed with HTTP ${res.status()}`)); return; }
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          const isPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
          if (isPreview) {
            sawPreviewResponse = true;
          } else {
            void res.json().then(json => {
              if (!json || typeof json.results !== 'object') {
                clearTimeout(timer); page.off('response', onResp); reject(new Error('Co-covered full cluster_all missing results')); return;
              }
              fullClusterMs = Date.now() - clusterStartedAt;
              clearTimeout(timer);
              page.off('response', onResp);
              resolve();
            }, err => { clearTimeout(timer); page.off('response', onResp); reject(err); });
          }
        };
        page.on('response', onResp);
      });

      const clusterRes = await watchPendingWithProgress(page, 'co-covered co-cluster', async () => {
        const respPromise = page.waitForResponse(
          r => r.url().includes('/api/cluster_all') && r.request().method() === 'POST',
          { timeout: CLUSTER_BUDGET_MS + 15_000 },
        );
        await page.getByTestId('cluster-run-button').click();
        const resp = await respPromise;
        expect(resp.ok()).toBe(true);
        return resp.json();
      }, { requireProgressIfPendingMs: 750 });
      expect(clusterRes.elapsedMs).toBeLessThan(CLUSTER_BUDGET_MS);
      await fullClusterPromise;
      expect(sawPreviewResponse, 'Expected display preview cluster_all before co-covered full refinement').toBe(true);
      await expect.poll(
        () => getState(page, s => s.datasets.every((d: any) => Object.keys(s.clusterAssignments[d.id] ?? {}).length > 0)),
        { timeout: 60_000 },
      ).toBe(true);
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 120_000 }).toBe(0);
      recordTiming('linked_pair', 'cluster_preview_ms', clusterRes.elapsedMs);
      recordTiming('linked_pair', 'cluster_full_ms', fullClusterMs);
      recordTiming('linked_pair', 'cluster_progress_delay_ms', clusterRes.progressDelayMs);

      const linkedDatasetIds = await getState(page, s => s.datasets.map((d: any) => d.id as string));
      const publishedRefillMs = await verifyPublishedRefill(page, linkedDatasetIds);
      recordTiming('linked_pair', 'refill_published_ms', publishedRefillMs);

      await runCoCoveredAnalysisAndSessionChecks(page, srv.baseUrl, LOCUS!, 'linked_pair');
      expect(errors).toEqual([]);
    } finally {
      await stopServer(srv);
      scratch.cleanup();
    }
  });
});
