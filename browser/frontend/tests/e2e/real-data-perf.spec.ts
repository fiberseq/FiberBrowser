/**
 * Permanent local owner-scale real-data performance regression suite.
 *
 * Skipped automatically unless all four required env vars are set:
 *   FIBERBROWSER_REALDATA_BAM_A      — path to primary deep real BAM
 *   FIBERBROWSER_REALDATA_BAM_B      — path to co-covered companion real BAM
 *   FIBERBROWSER_REALDATA_GENOME_DIR — local genomes folder (symlinked into scratch HOME; never downloaded)
 *   FIBERBROWSER_REALDATA_LOCUS      — target locus chrom:start-end covered by both BAMs
 *
 * Optional env vars:
 *   FIBERBROWSER_REALDATA_LABEL_A    — display label for BAM A
 *   FIBERBROWSER_REALDATA_LABEL_B    — display label for BAM B
 *   FIBERBROWSER_REALDATA_GENOME     — expected local genome id (default: dm6)
 *   FIBERBROWSER_PERF_OUT            — JSON path for structured benchmark output
 *
 * Zero private paths, sample IDs, read names, or unpublished loci live in this file.
 */
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmdirSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import type { Page, Request, Response } from '@playwright/test';
import { test, expect } from './fixtures/nativeDialogs';
import { panelButton, pickRandomPort, startServer, stopServer } from './fixtures/server';

const RAW_BAM_A = process.env.FIBERBROWSER_REALDATA_BAM_A?.trim() || '';
const RAW_BAM_B = process.env.FIBERBROWSER_REALDATA_BAM_B?.trim() || '';
const RAW_GENOME_DIR = process.env.FIBERBROWSER_REALDATA_GENOME_DIR?.trim() || '';
const LOCUS_RAW = process.env.FIBERBROWSER_REALDATA_LOCUS?.trim() || '';
const GENOME_ID = process.env.FIBERBROWSER_REALDATA_GENOME?.trim() || 'dm6';
const PERF_OUT = process.env.FIBERBROWSER_PERF_OUT?.trim() || '';

const BAM_A = RAW_BAM_A ? path.resolve(RAW_BAM_A) : '';
const BAM_B = RAW_BAM_B ? path.resolve(RAW_BAM_B) : '';
const GENOME_DIR = RAW_GENOME_DIR ? path.resolve(RAW_GENOME_DIR) : '';

const LABEL_A = process.env.FIBERBROWSER_REALDATA_LABEL_A?.trim()
  || (BAM_A ? path.basename(BAM_A).replace(/\.bam$/i, '') : 'Dataset A');
const LABEL_B = process.env.FIBERBROWSER_REALDATA_LABEL_B?.trim()
  || (BAM_B ? path.basename(BAM_B).replace(/\.bam$/i, '') : 'Dataset B');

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
const REALDATA_ENV_CONFIGURED = Boolean(RAW_BAM_A && RAW_BAM_B && RAW_GENOME_DIR && LOCUS_RAW);

function assertValidConfig() {
  expect(BAM_A && existsSync(BAM_A), `FIBERBROWSER_REALDATA_BAM_A missing or unreadable: ${RAW_BAM_A}`).toBe(true);
  expect(BAM_B && existsSync(BAM_B), `FIBERBROWSER_REALDATA_BAM_B missing or unreadable: ${RAW_BAM_B}`).toBe(true);
  expect(GENOME_DIR && existsSync(GENOME_DIR), `FIBERBROWSER_REALDATA_GENOME_DIR missing or unreadable: ${RAW_GENOME_DIR}`).toBe(true);
  expect(LOCUS, `FIBERBROWSER_REALDATA_LOCUS invalid (expected chrom:start-end): ${LOCUS_RAW}`).not.toBeNull();
}

function makeScratchHomeWithGenomes(genomeDir: string): { home: string; cleanup: () => void } {
  const scratchHome = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-realdata-perf-home-'));
  const dotFh = path.join(scratchHome, '.fiberhmm');
  const genomesLink = path.join(dotFh, 'genomes');
  mkdirSync(dotFh, { recursive: true });
  symlinkSync(genomeDir, genomesLink);
  return {
    home: scratchHome,
    cleanup: () => {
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

async function openPopoutPickerFromToolbar(page: Page) {
  const btn = page.getByTestId('cluster-popout-button');
  if (!(await btn.isVisible())) {
    await page.getByTestId('toolbar-group-toggle-cluster').first().click();
  }
  await expect(btn).toBeVisible({ timeout: 15_000 });
  await btn.click();
  await expect(page.getByTestId('cluster-popout-dialog')).toBeVisible({ timeout: 15_000 });
}

function median(values: number[]): number {
  if (!values.length) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1 ? sorted[mid] : Math.round((sorted[mid - 1] + sorted[mid]) / 2);
}

async function waitForPanelsSettledAt(page: Page, locus: Locus, minPanels = 2, timeoutMs = 150_000): Promise<void> {
  await expect.poll(
    () => page.evaluate(({ r, minN }: { r: Locus; minN: number }) => {
      const st = (window as any).__FIBERBROWSER_STORE__?.getState();
      if (!st) return false;
      const visibleIds = new Set<string>(
        (st.panels ?? [])
          .filter((p: any) => p.contentType === 'dataset' && !p.collapsed && p.datasetId)
          .map((p: any) => String(p.stateKey ?? p.datasetId)),
      );
      if (visibleIds.size < minN) return false;
      for (const key of visibleIds) {
        const t = st.readTrackStatus?.[key];
        if (!t || t.loading || t.stale || t.fetchFailed) return false;
        if (t.chrom !== r.chrom || t.start !== r.start || t.end !== r.end) return false;
        if (!(t.displayed > 0)) return false;
      }
      return true;
    }, { r: locus, minN: minPanels }),
    { timeout: timeoutMs },
  ).toBe(true);
}

test.describe('owner-scale real-data performance benchmark (local only)', () => {
  test.skip(!REALDATA_ENV_CONFIGURED, 'Set FIBERBROWSER_REALDATA_BAM_A, _B, _GENOME_DIR, and _LOCUS to run the real-data perf suite.');

  test('measure full workflow timings: startup, settle, full load, 5 pans, scan, cluster, refill, pop-out, Plots/Quantify, session reopen', async ({ page }) => {
    assertValidConfig();
    test.setTimeout(900_000);
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));

    const metrics: Record<string, unknown> = {};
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
      // ------------------------------------------------------------------
      // 1. Startup
      // ------------------------------------------------------------------
      const statusStarts = new Map<Request, number>();
      const statusLatenciesMs: number[] = [];
      let trackStartup = true;
      page.on('request', req => {
        if (trackStartup && req.url().includes('/api/status')) {
          statusStarts.set(req, Date.now());
        }
      });
      page.on('response', res => {
        const req = res.request();
        const t0 = statusStarts.get(req);
        if (t0 !== undefined) {
          statusStarts.delete(req);
          expect(res.ok(), `GET /api/status HTTP ${res.status()}`).toBe(true);
          statusLatenciesMs.push(Date.now() - t0);
        }
      });

      await page.addInitScript(() => {
        (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
        if (!sessionStorage.getItem('realdata-perf-init')) {
          localStorage.clear();
          sessionStorage.setItem('realdata-perf-init', '1');
          sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
        }
      });
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.setViewportSize({ width: 1680, height: 1050 });

      const bootStart = Date.now();
      let startupProgressMs: number | null = null;
      let bootDone = false;
      const progressPoller = (async () => {
        while (!bootDone) {
          if (startupProgressMs === null && await isAnyProgressVisible(page)) {
            startupProgressMs = Date.now() - bootStart;
          }
          await new Promise(r => setTimeout(r, 20));
        }
      })();

      await page.goto(srv.baseUrl, { waitUntil: 'domcontentloaded' });
      await page.waitForFunction(
        () => {
          const st = (window as any).__FIBERBROWSER_STORE__?.getState();
          if (!st || st.datasets.length !== 2 || !st.chrom) return false;
          return !(st.chrom === 'chr2L' && st.start === 1000000 && st.end === 1020000);
        },
        undefined,
        { timeout: 45_000 },
      );
      const autoJumpMs = Date.now() - bootStart;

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
        { timeout: 120_000 },
      ).toBe(true);
      const initialReadsMs = Date.now() - bootStart;
      bootDone = true;
      await progressPoller;

      await expect.poll(
        () => page.evaluate((gid: string) => {
          const s = (window as any).__FIBERBROWSER_STORE__?.getState();
          return Boolean(s && s.currentGenome === gid && s.hasFasta);
        }, GENOME_ID),
        { timeout: 30_000 },
      ).toBe(true);
      trackStartup = false;

      expect(statusLatenciesMs.length, 'Expected at least one /api/status response during startup').toBeGreaterThan(0);
      metrics.startup_status_max_ms = Math.max(...statusLatenciesMs);
      metrics.startup_status_latencies_ms = statusLatenciesMs;
      metrics.startup_progress_ms = startupProgressMs;
      metrics.startup_auto_jump_ms = autoJumpMs;
      metrics.startup_initial_reads_ms = initialReadsMs;

      // ------------------------------------------------------------------
      // 2. Navigate & Settle at target LOCUS + track full compact_all load
      // ------------------------------------------------------------------
      const navStart = Date.now();
      let fullCompactAllDoneMs: number | null = null;
      let firstPaintDoneMs: number | null = null;

      const onNavResp = (res: Response) => {
        if (!res.url().includes('/api/reads/compact_all') || !res.ok()) return;
        const u = new URL(res.url());
        if (u.searchParams.get('chrom') !== LOCUS!.chrom
            || Number(u.searchParams.get('start')) !== LOCUS!.start
            || Number(u.searchParams.get('end')) !== LOCUS!.end) {
          return;
        }
        const elapsed = Date.now() - navStart;
        if (u.searchParams.get('first_paint') === 'true') {
          firstPaintDoneMs = elapsed;
        } else if (u.searchParams.get('background') === 'true' || fullCompactAllDoneMs === null) {
          fullCompactAllDoneMs = elapsed;
        }
      };
      page.on('response', onNavResp);

      await page.evaluate((r: Locus) => {
        (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
      }, LOCUS!);
      await waitForPanelsSettledAt(page, LOCUS!, 2, 150_000);
      const navigateSettleMs = Date.now() - navStart;

      // Wait deterministically for any partial first_paint to be replaced by the full background=true set.
      await expect.poll(
        () => page.locator('[data-read-track-partial="true"]').count(),
        { timeout: 180_000 },
      ).toBe(0);
      await waitForPanelsSettledAt(page, LOCUS!, 2, 180_000);
      const fullCompactAllSettledMs = Date.now() - navStart;
      page.off('response', onNavResp);

      metrics.navigate_settle_ms = navigateSettleMs;
      metrics.navigate_first_paint_ms = firstPaintDoneMs;
      // Measure full_load_compact_all_ms consistently as full settled completion (body + decode + render,
      // zero partial tracks) across both first_paint+background and direct full-load execution paths.
      metrics.full_load_compact_all_ms = fullCompactAllSettledMs;
      metrics.full_load_compact_all_resp_ms = fullCompactAllDoneMs;

      // Also measure a real full working-set compact load on Dataset A (cold full_working_set=true request,
      // matching the post-cluster / "Load all reads" compact endpoint path).
      const datasetIds = await getState(page, s => s.datasets.map((d: any) => d.id as string));
      const fullCompactStart = Date.now();
      const fullCompactUrl = new URL(`${srv.baseUrl}/api/reads/compact`);
      fullCompactUrl.searchParams.set('dataset_id', datasetIds[0]);
      fullCompactUrl.searchParams.set('chrom', LOCUS!.chrom);
      fullCompactUrl.searchParams.set('start', String(LOCUS!.start));
      fullCompactUrl.searchParams.set('end', String(LOCUS!.end));
      fullCompactUrl.searchParams.set('max_reads', '1000');
      fullCompactUrl.searchParams.set('full_working_set', 'true');
      fullCompactUrl.searchParams.set('include_layers', 'true');
      fullCompactUrl.searchParams.set('include_layer_qualities', 'true');
      fullCompactUrl.searchParams.set('include_sv_summary', 'true');
      const fullCompactResp = await page.request.get(fullCompactUrl.toString(), {
        headers: { Accept: 'application/vnd.fiberbrowser.reads.v1' },
        timeout: 180_000,
      });
      expect(fullCompactResp.ok(), `full_working_set /api/reads/compact HTTP ${fullCompactResp.status()}`).toBe(true);
      const fullCompactBytes = (await fullCompactResp.body()).byteLength;
      const fullLoadCompactMs = Date.now() - fullCompactStart;
      expect(fullCompactBytes).toBeGreaterThan(100);
      metrics.full_load_compact_ms = fullLoadCompactMs;
      metrics.full_load_compact_bytes = fullCompactBytes;

      // ------------------------------------------------------------------
      // 3. 5 Small Pans (~5% viewport shifts)
      // ------------------------------------------------------------------
      const span = LOCUS!.end - LOCUS!.start;
      const step = Math.max(100, Math.round(span * 0.05));
      const panOffsets = [step, 2 * step, step, -step, -2 * step];
      const panTimingsMs: number[] = [];
      let panCompactAllCount = 0;

      for (const offset of panOffsets) {
        const target: Locus = {
          chrom: LOCUS!.chrom,
          start: Math.max(0, LOCUS!.start + offset),
          end: Math.max(span, LOCUS!.end + offset),
        };
        let reqCount = 0;
        const onPanReq = (req: Request) => {
          if (req.url().includes('/api/reads/compact_all')) reqCount += 1;
        };
        page.on('request', onPanReq);
        const t0 = Date.now();
        await page.evaluate((r: Locus) => {
          (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
        }, target);
        await waitForPanelsSettledAt(page, target, 2, 120_000);
        const elapsed = Date.now() - t0;
        page.off('request', onPanReq);
        panTimingsMs.push(elapsed);
        panCompactAllCount += reqCount;
      }

      metrics.pan_small_ms = panTimingsMs;
      metrics.pan_small_median_ms = median(panTimingsMs);
      metrics.pan_small_max_ms = Math.max(...panTimingsMs);
      metrics.pan_small_total_ms = panTimingsMs.reduce((a, b) => a + b, 0);
      metrics.pan_small_requests = panCompactAllCount;

      // Return to exact LOCUS before scan/clustering.
      await page.evaluate((r: Locus) => {
        (window as any).__FIBERBROWSER_STORE__.getState().setViewport(r.chrom, r.start, r.end);
      }, LOCUS!);
      await waitForPanelsSettledAt(page, LOCUS!, 2, 120_000);

      // ------------------------------------------------------------------
      // 4. Scan Peaks
      // ------------------------------------------------------------------
      const scanStart = Date.now();
      const scanRespPromise = page.waitForResponse(
        r => r.url().includes('/api/scan_peaks') && r.request().method() === 'POST',
        { timeout: 90_000 },
      );
      const scanBtn = page.locator('[data-copilot-anchor="scan-peaks-button"]').first();
      if (!(await scanBtn.isVisible())) {
        await page.getByTestId('toolbar-group-toggle-cluster').first().click();
      }
      await expect(scanBtn).toBeVisible({ timeout: 10_000 });
      await scanBtn.click();
      const scanResp = await scanRespPromise;
      expect(scanResp.ok(), `scan_peaks HTTP ${scanResp.status()}`).toBe(true);
      const scanJson = await scanResp.json();
      const scanPeaksMs = Date.now() - scanStart;
      expect((scanJson.peaks ?? []).length).toBeGreaterThan(0);
      metrics.scan_peaks_ms = scanPeaksMs;
      metrics.scan_peaks_count = (scanJson.peaks ?? []).length;

      // ------------------------------------------------------------------
      // 5 & 6. Cluster Preview + Full Refinement (cluster_all)
      // ------------------------------------------------------------------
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

      const clusterStart = Date.now();
      let previewMs: number | null = null;
      let fullRefinementMs: number | null = null;
      let expectedFullAssigned = 0;
      const fullDone = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          page.off('response', onResp);
          reject(new Error('Full cluster_all refinement timed out'));
        }, 240_000);
        const onResp = (res: Response) => {
          if (!res.url().includes('/api/cluster_all') || res.request().method() !== 'POST') return;
          if (!res.ok()) {
            clearTimeout(timer);
            page.off('response', onResp);
            reject(new Error(`cluster_all HTTP ${res.status()}`));
            return;
          }
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          const isPreview = Array.isArray(body?.viewports) && body.viewports.some((v: any) => Array.isArray(v?.read_ids));
          const elapsed = Date.now() - clusterStart;
          if (isPreview) {
            if (previewMs === null) previewMs = elapsed;
          } else {
            fullRefinementMs = elapsed;
            clearTimeout(timer);
            page.off('response', onResp);
            void res.json()
              .then((payload: any) => {
                const counts = Object.values((payload?.results ?? {}) as Record<string, any>)
                  .map(r => Object.keys(r?.assignments ?? {}).length);
                expectedFullAssigned = Math.max(0, ...counts);
              })
              .catch(() => { /* ignore */ })
              .finally(() => resolve());
          }
        };
        page.on('response', onResp);
      });

      await page.getByTestId('cluster-run-button').click();
      await fullDone;
      if (expectedFullAssigned > 0) {
        await expect.poll(
          () => getState(page, s =>
            Math.max(0, ...s.datasets.map((d: any) => Object.keys(s.clusterAssignments[d.id] ?? {}).length)),
          ),
          { timeout: 60_000 },
        ).toBeGreaterThanOrEqual(expectedFullAssigned);
      }
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 120_000 }).toBe(0);
      const clusterFullSettledMs = Date.now() - clusterStart;

      const assignedCounts = await getState(page, s =>
        s.datasets.map((d: any) => Object.keys(s.clusterAssignments[d.id] ?? {}).length),
      );
      expect(assignedCounts[0]).toBeGreaterThan(0);
      expect(assignedCounts[1]).toBeGreaterThan(0);

      metrics.cluster_preview_ms = previewMs;
      metrics.cluster_full_ms = fullRefinementMs;
      metrics.cluster_full_settled_ms = clusterFullSettledMs;
      metrics.cluster_assigned_counts = assignedCounts;

      // ------------------------------------------------------------------
      // 7. Published Refill (assign_to_clusters)
      // ------------------------------------------------------------------
      const refillStart = Date.now();
      const seenPublished = new Set<string>();
      const refillDone = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          page.off('response', onResp);
          reject(new Error('Published assign_to_clusters timed out'));
        }, 180_000);
        const onResp = (res: Response) => {
          if (!res.url().includes('/api/assign_to_clusters') || res.request().method() !== 'POST') return;
          let body: any = null;
          try { body = res.request().postDataJSON(); } catch { /* ignore */ }
          if (body?.publish === false) return;
          if (!res.ok()) {
            clearTimeout(timer);
            page.off('response', onResp);
            reject(new Error(`Published assign_to_clusters HTTP ${res.status()}`));
            return;
          }
          for (const dsId of (body?.dataset_ids ?? []) as string[]) {
            if (datasetIds.includes(dsId)) seenPublished.add(dsId);
          }
          if (datasetIds.every(id => seenPublished.has(id))) {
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
      }, datasetIds);
      await refillDone;
      const refillPublishedMs = Date.now() - refillStart;

      await expect.poll(
        () => page.evaluate((dsIds: string[]) => {
          const st = (window as any).__FIBERBROWSER_STORE__.getState();
          return dsIds.every(id => Boolean(st.clusterRefillInfo?.[id]?.total > 0 && st.clusterRefillInfo?.[id]?.written));
        }, datasetIds),
        { timeout: 30_000 },
      ).toBe(true);

      await page.evaluate((dsIds: string[]) => {
        const st = (window as any).__FIBERBROWSER_STORE__.getState();
        for (const dsId of dsIds) st.setClusterFocus(dsId, new Set());
      }, datasetIds);
      await expect.poll(() => page.getByTestId('panel-busy').count(), { timeout: 60_000 }).toBe(0);
      metrics.refill_published_ms = refillPublishedMs;

      // ------------------------------------------------------------------
      // 8. Linked Pop-Out
      // ------------------------------------------------------------------
      const sharedCluster = await getState(page, s => {
        const aMap: Record<string, number> = s.clusterAssignments[s.datasets[0].id] ?? {};
        const bMap: Record<string, number> = s.clusterAssignments[s.datasets[1].id] ?? {};
        const countsA: Record<number, number> = {};
        const countsB: Record<number, number> = {};
        for (const cid of Object.values(aMap)) if (Number(cid) >= 0) countsA[Number(cid)] = (countsA[Number(cid)] ?? 0) + 1;
        for (const cid of Object.values(bMap)) if (Number(cid) >= 0) countsB[Number(cid)] = (countsB[Number(cid)] ?? 0) + 1;
        const both = Object.keys(countsA).map(Number).filter(c => (countsB[c] ?? 0) > 0)
          .sort((x, y) => Math.min(countsA[y], countsB[y]) - Math.min(countsA[x], countsB[x]));
        return both.length ? both[0] : null;
      });
      expect(sharedCluster).not.toBeNull();
      const targetCid = sharedCluster!;

      await openPopoutPickerFromToolbar(page);
      const visibleCids = await page.locator('[data-testid^="popout-cluster-checkbox-"]').evaluateAll(els =>
        els.map(el => Number(el.getAttribute('data-testid')!.replace('popout-cluster-checkbox-', ''))),
      );
      for (const cid of visibleCids) {
        await page.getByTestId(`popout-cluster-checkbox-${cid}`).setChecked(cid === targetCid);
      }

      const popoutStart = Date.now();
      const popRespPromise = page.waitForResponse(
        r => r.url().includes('/api/datasets/pop_out_clusters') && r.request().method() === 'POST',
        { timeout: 180_000 },
      );
      await page.getByTestId('popout-confirm-button').click();
      const popResp = await popRespPromise;
      expect(popResp.ok(), `pop_out_clusters HTTP ${popResp.status()}`).toBe(true);
      const popoutApiMs = Date.now() - popoutStart;
      await expect(page.getByTestId('cluster-popout-dialog')).toHaveCount(0, { timeout: 30_000 });
      await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 120_000 }).toBe(0);
      const popoutTotalMs = Date.now() - popoutStart;

      const popouts = await getState(page, s =>
        s.datasets
          .filter((d: any) => d.read_pool?.kind === 'cluster')
          .map((d: any) => ({
            id: d.id as string,
            label: d.label as string,
            count: d.read_pool.count as number,
            digest: d.read_pool.membership_digest as string,
          })),
      );
      expect(popouts).toHaveLength(2);
      metrics.popout_api_ms = popoutApiMs;
      metrics.popout_total_ms = popoutTotalMs;
      metrics.popout_counts = popouts.map(p => p.count);

      // ------------------------------------------------------------------
      // 9. Plots + Quantify
      // ------------------------------------------------------------------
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
      metrics.plots_ms = Date.now() - plotsStart;
      await page.getByTestId('workspace-browser').click();
      await expect(ws).toBeHidden({ timeout: 15_000 });

      const quantStart = Date.now();
      await panelButton(page, 'quantify-window').first().click();
      const quantHost = page.getByTestId('quant-host-card');
      await expect(quantHost).toBeVisible({ timeout: 20_000 });
      await quantHost.getByTestId('quant-comparison').selectOption('datasets');
      await expect(quantHost).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
      metrics.quantify_ms = Date.now() - quantStart;
      await page.getByTestId('analysis-panel-header-quantify-window').getByRole('button', { name: 'Close panel' }).click();
      await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().setQuantWindow(null));

      // ------------------------------------------------------------------
      // 10. Session Save + Reopen
      // ------------------------------------------------------------------
      const sessDir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-perf-session-'));
      const sessionPath = path.join(sessDir, 'perf-session.json');
      try {
        const saveStart = Date.now();
        const dlPromise = page.waitForEvent('download');
        await page.getByTestId('save-session-button').click();
        await (await dlPromise).saveAs(sessionPath);
        const sessionSaveMs = Date.now() - saveStart;
        const saved = JSON.parse(readFileSync(sessionPath, 'utf8'));
        expect(saved.version).toBe('2.1');
        metrics.session_save_ms = sessionSaveMs;

        const reopenStart = Date.now();
        await page.reload({ waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().datasets.length), { timeout: 30_000 });
        await page.route(/\/api\/pick_file(?:\?|$)/, route =>
          route.fulfill({ json: { success: true, path: sessionPath, paths: [sessionPath] } }),
        );
        const importStart = Date.now();
        const [imported] = await Promise.all([
          page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST', { timeout: 180_000 }),
          page.getByTestId('load-file-button').click(),
        ]);
        expect(imported.ok(), `session/import HTTP ${imported.status()}`).toBe(true);
        const sessionImportApiMs = Date.now() - importStart;

        await expect.poll(
          () => getState(page, s => s.datasets.filter((d: any) => d.read_pool?.kind === 'cluster').length),
          { timeout: 60_000 },
        ).toBe(2);
        const sessionReopenReadyMs = Date.now() - reopenStart;

        await waitForPanelsSettledAt(page, LOCUS!, 2, 120_000);
        const sessionReopenSettledMs = Date.now() - reopenStart;

        const restored = await getState(page, s =>
          s.datasets
            .filter((d: any) => d.read_pool?.kind === 'cluster')
            .map((d: any) => ({
              label: d.label as string,
              count: d.read_pool.count as number,
              digest: d.read_pool.membership_digest as string,
            })),
        );
        for (const orig of popouts) {
          const found = restored.find(r => r.label === orig.label);
          expect(found, `Restored pop-out missing: ${orig.label}`).toBeTruthy();
          expect(found!.digest).toBe(orig.digest);
          expect(found!.count).toBe(orig.count);
        }

        metrics.session_import_api_ms = sessionImportApiMs;
        metrics.session_reopen_ms = sessionReopenReadyMs;
        metrics.session_reopen_settled_ms = sessionReopenSettledMs;
        metrics.session_roundtrip_ms = sessionSaveMs + sessionReopenReadyMs;
      } finally {
        try { unlinkSync(sessionPath); } catch { /* ignore */ }
        try { rmdirSync(sessDir); } catch { /* ignore */ }
      }

      expect(errors).toEqual([]);

      if (PERF_OUT) {
        mkdirSync(path.dirname(PERF_OUT), { recursive: true });
        writeFileSync(PERF_OUT, JSON.stringify(metrics, null, 2));
      }
    } finally {
      await stopServer(srv);
      scratch.cleanup();
    }
  });
});
