/**
 * Cluster refill (3.1.4): hiding clusters fills the display from the visible clusters' members in the whole working
 * set, not only from the reads the fit labelled. The demo BAM's view holds ~3,200 reads, more than the display limit
 * set here (150). The fit here is the displayed-reads preview whose full refinement the hide stops (the owner's
 * case: 2,000 fitted reads of ~24,000).
 */
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
test.use({ fixtureBam: 'demo' });

const CAP = 150;

async function previewFit(page: Page, baseUrl: string, region: { chrom: string; start: number; end: number }, k: number) {
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear();
  });
  await page.setViewportSize({ width: 1800, height: 1050 });
  await page.goto(`${baseUrl}/?chrom=${region.chrom}&start=${region.start}&end=${region.end}`);
  await page.waitForFunction(() => !!window.__FIBERBROWSER_STORE__?.getState().datasets.length);
  await page.evaluate(({ region, k, cap }) => {
    const store = window.__FIBERBROWSER_STORE__!;
    const midpoint = Math.floor((region.start + region.end) / 2);
    const rule = { ...store.getState().peakRules[0], id: 'test', enabled: true, name: 'test', color: '#167dcd' };
    store.setState({ clusterPreparationCount: 10000, clusterMethod: 'kmeans', clusterK: k,
      readDisplayMode: 'all', allReadsDisplayCap: cap, spanningOnly: false, minFootprints: 0, minFootprintsAuto: false,
      clusterPeakMode: 'accessibility', selectedPeaks: new Set([0]),
      peakRules: [rule], peaksByRule: { test: [{ start: midpoint - 300, end: midpoint + 300, index: 0, layer: 0 }] }, peaksLocked: true } as any);
    store.getState().setViewport(region.chrom, region.start, region.end);
  }, { region, k, cap: CAP });
  await page.waitForFunction(cap => Object.values(window.__FIBERBROWSER_STORE__!.getState().activeReadIds).some(ids => ids.length === cap), CAP);
  // The full refinement is held: the fit is the displayed-reads preview (hiding a cluster then stops the refinement).
  let calls = 0;
  await page.route('**/api/cluster_all?*', async route => {
    calls += 1;
    if (calls >= 2) return;   // never answered: the refinement stays pending until the hide stops it
    await route.continue();
  });
  await page.getByTestId('cluster-run-button').click();
  await expect(page.getByTestId('analysis-progress')).toContainText('Preview shown', { timeout: 30_000 });
  // The Clusters panel (its "Fill from all reads" row).
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().openAnalysisPanel('cluster-detail'));
  return page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    const key = Object.keys(s.clusterAssignments)[0];
    return { key, fitted: { ...s.clusterAssignments[key] } };
  });
}

/** Every working-set read assigned to the stored fit by the server (the reference the display must match). */
async function wholeSetAssignments(page: Page, region: { chrom: string; start: number; end: number }, key: string, maxDistance: number,
  filters: { minFootprints?: number; maxGap?: number } = {}) {
  const { minFootprints = 0, maxGap = 500 } = filters;
  return page.evaluate(async ({ key, region, maxDistance, minFootprints, maxGap }) => {
    const s = window.__FIBERBROWSER_STORE__!.getState() as any;
    const body = { peak_regions: s.clusterPeakRegions, cluster_patterns: {}, cluster_centroids: s.clusterCentroids,
      cluster_peak_widths: s.clusterPeakWidths, dataset_ids: [key], subnucleosomal_threshold: 90, accessibility_threshold: 0.5,
      overlap_mode: s.dynamicOverlapMode, max_distance: maxDistance, sample_seed: s.analysisSampleSeed };
    const r = await fetch(`/api/assign_to_clusters?chrom=${region.chrom}&start=${region.start}&end=${region.end}&spanning=false&min_footprints=${minFootprints}&max_terminal_gap=${maxGap}`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const j = await r.json();
    return { assignments: j.results[key].assignments as Record<string, number>, working: j.results[key].working_count as number };
  }, { key, region, maxDistance, minFootprints, maxGap });
}

async function showOnly(page: Page, key: string, visible: number[]) {
  await page.evaluate(({ key, visible }) => window.__FIBERBROWSER_STORE__!.getState().setClusterFocus(key, new Set(visible)), { key, visible });
}

async function displayed(page: Page, key: string) {
  return page.evaluate(key => {
    const s = window.__FIBERBROWSER_STORE__!.getState();
    return { ids: [...(s.activeReadIds[key] ?? [])], assignments: { ...s.clusterAssignments[key] } };
  }, key);
}

test('hiding clusters fills the display from the visible clusters\' members in the whole working set (one, two, several)', async ({ page, server }) => {
  test.setTimeout(120_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 5);
  expect(Object.keys(fitted).length).toBe(CAP);   // the fit is the displayed reads
  const clusters = [...new Set(Object.values(fitted))].filter(c => c >= 0).sort((a, b) => a - b);
  expect(clusters.length).toBeGreaterThanOrEqual(4);

  // The smallest cluster first (its fitted members are far fewer than the display limit).
  const bySize = [...clusters].sort((a, b) => Object.values(fitted).filter(c => c === a).length - Object.values(fitted).filter(c => c === b).length);
  const cases = [[bySize[0]], [bySize[0], bySize[1]], bySize.slice(0, Math.min(4, bySize.length - 1))];
  for (const visible of cases) {
    await showOnly(page, key, visible);
    const truth = await wholeSetAssignments(page, region, key, 0.5);
    // The final label of each working-set read: the fit's, else the refill's.
    const final = Object.fromEntries(Object.entries(truth.assignments).map(([id, c]) => [id, id in fitted ? fitted[id] : c]));
    const members = Object.keys(final).filter(id => visible.includes(final[id]));
    const expected = Math.min(CAP, members.length);
    await expect.poll(async () => (await displayed(page, key)).ids.length, { timeout: 30_000 }).toBe(expected);
    const shown = await displayed(page, key);
    await expect(page.getByTestId('cluster-refill-status')).toHaveCount(1, { timeout: 30_000 });
    expect(shown.ids.every(id => visible.includes(shown.assignments[id]))).toBe(true);
    // Drawn from the whole working set: more than the fitted members when the limit allows.
    const fittedMembers = Object.keys(fitted).filter(id => visible.includes(fitted[id])).length;
    expect(shown.ids.length).toBeGreaterThan(fittedMembers);
    expect(shown.ids.some(id => !(id in fitted))).toBe(true);
    // Counts from the whole working set, not the display.
    const text = (await page.getByTestId('cluster-refill-status').innerText()).replace(/ /g, ' ');
    const n = (x: number) => x.toLocaleString('en-US');
    expect(text).toContain(members.length <= CAP
      ? `${n(members.length)} of ${n(truth.working)} reads (all shown)`
      : `showing ${n(CAP)} of ${n(members.length)} (${n(truth.working)} reads)`);
    // Per-cluster frequencies (the cluster list, Read Stats' cluster scopes) are the whole working set's.
    const counts = await page.evaluate(key => {
      const out: Record<string, number> = {};
      for (const c of Object.values(window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[key])) out[c] = (out[c] ?? 0) + 1;
      return out;
    }, key);
    for (const c of clusters) expect(counts[c]).toBe(Object.values(final).filter(x => x === c).length);
  }
  // Every cluster shown again: the fit's own labels come back (nothing narrows the default display).
  await page.evaluate(key => window.__FIBERBROWSER_STORE__!.getState().setClusterFocus(key, null), key);
  await expect.poll(() => page.evaluate(key => ({ ...window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[key] }), key),
    { timeout: 30_000 }).toEqual(fitted);
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(0);
});

test('fewer visible reads than the limit: every one is shown; refill off keeps the fitted members only', async ({ page, server }) => {
  test.setTimeout(120_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 8);
  const smallest = [...new Set(Object.values(fitted))].filter(c => c >= 0)
    .sort((a, b) => Object.values(fitted).filter(c => c === a).length - Object.values(fitted).filter(c => c === b).length)[0];
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().setClusterRefill(false));
  await showOnly(page, key, [smallest]);
  const fittedMembers = Object.keys(fitted).filter(id => fitted[id] === smallest).length;
  await expect.poll(async () => (await displayed(page, key)).ids.length, { timeout: 30_000 }).toBe(fittedMembers);
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(0);
  await page.getByTestId('cluster-refill-toggle').check();
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(1, { timeout: 30_000 });
  const truth = await wholeSetAssignments(page, region, key, 0.5);
  const members = Object.keys(truth.assignments).filter(id => (id in fitted ? fitted[id] : truth.assignments[id]) === smallest);
  expect(members.length).toBeGreaterThan(fittedMembers);
  // A display limit above the cluster's whole-set size: every member is shown.
  const limit = Math.max(CAP, members.length + 25);
  await page.evaluate(limit => window.__FIBERBROWSER_STORE__!.setState({ allReadsDisplayCap: limit } as any), limit);
  await expect(page.getByTestId('cluster-refill-status')).toContainText(
    `${members.length.toLocaleString('en-US')} of ${truth.working.toLocaleString('en-US')} reads (all shown)`, { timeout: 30_000 });
  await expect.poll(async () => (await displayed(page, key)).ids.length, { timeout: 30_000 }).toBe(members.length);
  const shown = await displayed(page, key);
  expect(new Set(shown.ids)).toEqual(new Set(members));
});

/** Each cluster's reads in the panel's live assignments (what the cluster list and Read Stats count). */
async function storeCounts(page: Page, key: string) {
  return page.evaluate(key => {
    const out: Record<string, number> = {};
    for (const c of Object.values(window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[key])) out[c] = (out[c] ?? 0) + 1;
    return out;
  }, key);
}

function finalCounts(truth: Record<string, number>, fitted: Record<string, number>) {
  const out: Record<string, number> = {};
  for (const [id, c] of Object.entries(truth)) { const l = id in fitted ? fitted[id] : c; out[l] = (out[l] ?? 0) + 1; }
  return out;
}

test('read filters apply before assignment; a later pass starts from the fit; refill off restores the fit', async ({ page, server }) => {
  test.setTimeout(180_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 4);
  const c = Object.values(fitted).find(x => x >= 0)!;
  await showOnly(page, key, [c]);
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(1, { timeout: 30_000 });
  const refillTotal = () => page.evaluate(key => window.__FIBERBROWSER_STORE__!.getState().clusterRefillInfo[key]?.total ?? null, key);
  const inScope = (mf: number, gap: number) => page.evaluate(async ({ key, region, mf, gap }) => {
    const r = await fetch(`/api/reads/compact?chrom=${region.chrom}&start=${region.start}&end=${region.end}&dataset_id=${key}&max_reads=1`
      + `&min_footprints=${mf}&spanning=false&hide_terminal_gaps=true&terminal_gap_threshold=${gap}&max_terminal_gap=${gap}`);
    return (await r.json()).total_in_scope as number;
  }, { key, region, mf, gap });
  const all = await refillTotal();
  expect(all).toBe(await inScope(0, 500));
  // Min footprints, then Max gap: the refill's working set is the read track's under the same filters, and the
  // cluster counts are that set's (reads the earlier pass added and the filter now drops are gone).
  for (const [setting, mf, gap] of [[{ minFootprints: 20 }, 20, 500], [{ minFootprints: 0, terminalGapThreshold: 100 }, 0, 100]] as const) {
    await page.evaluate(setting => window.__FIBERBROWSER_STORE__!.setState(setting as any), setting);
    const expected = await inScope(mf, gap);
    expect(expected).toBeLessThan(all!);
    await expect.poll(refillTotal, { timeout: 30_000 }).toBe(expected);
    const truth = await wholeSetAssignments(page, region, key, 0.5, { minFootprints: mf, maxGap: gap });
    expect(truth.working).toBe(expected);
    await expect.poll(() => storeCounts(page, key), { timeout: 30_000 }).toEqual(finalCounts(truth.assignments, fitted));
  }
  // A stricter cutoff: reads the first pass placed can become Unassigned.
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.setState({ terminalGapThreshold: 500 } as any));
  await expect.poll(refillTotal, { timeout: 30_000 }).toBe(all);
  const loose = (await storeCounts(page, key))['-1'] ?? 0;
  await page.evaluate(() => window.__FIBERBROWSER_STORE__!.getState().setClusterRefillMaxDistance(0.05));
  const strict = await wholeSetAssignments(page, region, key, 0.05);
  const want = finalCounts(strict.assignments, fitted);
  expect(want['-1'] ?? 0).toBeGreaterThan(loose);
  await expect.poll(() => storeCounts(page, key), { timeout: 30_000 }).toEqual(want);
  // Off: the fit's own assignments again, and the display draws only its members.
  await page.getByTestId('cluster-refill-toggle').uncheck();
  await expect.poll(() => page.evaluate(key => ({ ...window.__FIBERBROWSER_STORE__!.getState().clusterAssignments[key] }), key), { timeout: 30_000 })
    .toEqual(fitted);
  const fittedMembers = Object.keys(fitted).filter(id => fitted[id] === c).length;
  await expect.poll(async () => (await displayed(page, key)).ids.length, { timeout: 30_000 }).toBe(fittedMembers);
});
