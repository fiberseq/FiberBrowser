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
      overlap_mode: s.dynamicOverlapMode, max_distance: maxDistance, sample_seed: s.analysisSampleSeed, publish: false };
    for (let attempt = 0; attempt < 5; attempt += 1) {
      const r = await fetch(`/api/assign_to_clusters?chrom=${region.chrom}&start=${region.start}&end=${region.end}&spanning=false&min_footprints=${minFootprints}&max_terminal_gap=${maxGap}`,
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      const j = await r.json();
      if (j?.results?.[key]) {
        return { assignments: j.results[key].assignments as Record<string, number>, working: j.results[key].working_count as number };
      }
      if (!j?.stale) throw new Error(`assign_to_clusters missing results[${key}]: ${JSON.stringify(j)}`);
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error(`assign_to_clusters remained stale for ${key}`);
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

/** 3.1.5: a sort with hidden clusters only reorders the reads already labelled. It starts no refill pass and no read
 * refetch, keeps the labels, and orders the reads of every visible cluster by the sort; refill on and off, one cluster
 * focused or one hidden among several, and nothing hidden. Each sort's wall-clock is logged and bounded. */
test('sorting with hidden clusters starts no refill pass or refetch and orders each visible cluster', async ({ page, server }) => {
  test.setTimeout(300_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 4);
  const bySize = [...new Set(Object.values(fitted))].filter(c => c >= 0)
    .sort((a, b) => Object.values(fitted).filter(c => c === b).length - Object.values(fitted).filter(c => c === a).length);
  const select = page.locator('[data-testid="toolbar-group-sort"] select');
  if (!await select.isVisible()) await page.getByTestId('toolbar-group-toggle-sort').click();
  const occupancy = (await select.locator('option').evaluateAll(os => os.map(o => (o as HTMLOptionElement).value)))
    .filter(v => v.startsWith('occupancy@')).slice(0, 2);
  expect(occupancy.length).toBeGreaterThan(0);
  const settled = async () => {
    await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
    await page.waitForTimeout(300);
  };
  const rows: unknown[] = [];
  const sortAndCheck = async (label: string, mode: string) => {
    await select.selectOption(mode);
    const before = await page.evaluate(k => {
      const s = window.__FIBERBROWSER_STORE__!.getState() as any;
      (window as any).__sortKeep = { a: s.clusterAssignments[k], info: s.clusterRefillInfo[k] };
      return { requestKey: s.clusterRefillInfo[k]?.requestKey ?? null };
    }, key);
    const started: string[] = [];
    const onRequest = (r: any) => { const u: string = r.url(); if (/\/api\/(assign_to_clusters|reads\/compact|cluster_all)/.test(u)) started.push(u.replace(/\?.*/, '')); };
    let sorts = 0;
    const answers: any[] = [];
    // (The pass's sort warm-ups answer no results: only the sorts the button sent.)
    const onResponse = (r: any) => { if (r.url().includes('/api/sort_reads') && !r.url().includes('warm=true')) { sorts += 1; answers.push(r.json().catch(() => null)); } };
    page.on('request', onRequest); page.on('response', onResponse);
    const t0 = Date.now();
    await page.getByTestId('sort-run-button').click();
    await expect.poll(() => sorts, { timeout: 60_000 }).toBeGreaterThan(0);
    await expect(page.getByTestId('sort-run-button')).not.toHaveAttribute('aria-busy', 'true', { timeout: 60_000 });
    await expect(page.getByTestId('analysis-progress').getByRole('button', { name: 'Stop refinement' })).toHaveCount(0, { timeout: 60_000 });
    const ms = Date.now() - t0;
    await settled();
    page.off('request', onRequest); page.off('response', onResponse);
    const after = await page.evaluate(k => {
      const s = window.__FIBERBROWSER_STORE__!.getState() as any;
      const keep = (window as any).__sortKeep;
      const rank = new Map<string, number>((s.readSortOrder[k] ?? []).map((id: string, i: number) => [id, i]));
      const shown: string[] = s.activeReadIds[k] ?? [];
      const a = s.clusterAssignments[k] ?? {};
      // Within each visible cluster the displayed reads follow the sort (reads it did not order go after).
      let inversions = 0;
      for (let i = 1; i < shown.length; i++) {
        if (a[shown[i]] !== a[shown[i - 1]]) continue;
        if ((rank.get(shown[i - 1]) ?? Infinity) > (rank.get(shown[i]) ?? Infinity)) inversions += 1;
      }
      const focus = s.clusterFocus[k];
      return { sameLabels: s.clusterAssignments[k] === keep.a, sameInfo: s.clusterRefillInfo[k] === keep.info,
        requestKey: s.clusterRefillInfo[k]?.requestKey ?? null, shown: shown.length, ordered: shown.filter(id => rank.has(id)).length,
        inversions, outside: focus?.size ? shown.filter(id => !focus.has(a[id])).length : 0,
        members: focus?.size ? Object.keys(a).filter(id => focus.has(a[id])).length : Object.keys(a).length,
        working: s.clusterRefillInfo[k]?.total ?? null };
    }, key);
    // Against the server's own answer (the full sort, the last one): every displayed read it ordered is in its order
    // within each cluster, and (a read-ordering sort) it ordered every displayed read.
    const full = (await Promise.all(answers)).filter(Boolean).at(-1);
    const serverOrder: string[] = Object.values(full?.results ?? {}).flatMap((r: any) => r.read_sort_order ?? []);
    const shownNow = await page.evaluate(k => {
      const s = window.__FIBERBROWSER_STORE__!.getState() as any;
      return (s.activeReadIds[k] ?? []).map((id: string) => [id, s.clusterAssignments[k]?.[id]]);
    }, key) as Array<[string, number]>;
    const serverRank = new Map(serverOrder.map((id, i) => [id, i]));
    let serverInversions = 0;
    for (let i = 1; i < shownNow.length; i++) {
      const [a, ca] = shownNow[i - 1], [b, cb] = shownNow[i];
      if (ca === cb && serverRank.has(a) && serverRank.has(b) && serverRank.get(a)! > serverRank.get(b)!) serverInversions += 1;
    }
    const unordered = serverOrder.length ? shownNow.filter(([id]) => !serverRank.has(id)).length : 0;
    const row = { label, mode, ms, started, ...after, serverOrdered: serverOrder.length, serverInversions, unordered };
    rows.push(row); console.log('SORT_REFILL', JSON.stringify(row));
    expect(serverInversions).toBe(0);
    expect(unordered).toBe(0);
    expect(started, `${label} ${mode}: a sort started a refill pass or a read refetch`).toEqual([]);
    expect(after.sameLabels && after.sameInfo).toBe(true);
    expect(after.requestKey).toBe(before.requestKey);
    expect(after.outside).toBe(0);
    expect(after.inversions).toBe(0);
    // The demo view's sort answers in well under a second or two; a refill pass or a refetch would not. (Projection is
    // only logged: its t-SNE map over a refilled cluster's whole-set members is its own cost; FIX_SORT_SLOW.md.)
    if (mode !== 'projection') expect(ms).toBeLessThan(15_000);
  };
  const modes = [...occupancy, 'similarity', 'projection'];

  // One cluster focused, refill on (the largest: its whole-set members are many more than the fit's).
  await showOnly(page, key, [bySize[0]]);
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(1, { timeout: 30_000 });
  await settled();
  for (const m of modes) await sortAndCheck('one focused, refill on', m);
  // Several shown, one hidden.
  await showOnly(page, key, bySize.slice(0, -1));
  await expect.poll(() => page.evaluate(k => !!window.__FIBERBROWSER_STORE__!.getState().clusterRefillInfo[k]?.written, key), { timeout: 30_000 }).toBe(true);
  await settled();
  for (const m of occupancy) await sortAndCheck('one hidden, refill on', m);
  // Refill off.
  await showOnly(page, key, [bySize[0]]);
  await page.getByTestId('cluster-refill-toggle').uncheck();
  await expect(page.getByTestId('cluster-refill-status')).toHaveCount(0, { timeout: 30_000 });
  await settled();
  for (const m of occupancy) await sortAndCheck('one focused, refill off', m);
  // Nothing hidden.
  await page.evaluate(k => window.__FIBERBROWSER_STORE__!.getState().setClusterFocus(k, null), key);
  await settled();
  for (const m of occupancy) await sortAndCheck('nothing hidden', m);
  console.log('SORT_REFILL_ALL', JSON.stringify(rows));
});

/** A Sort clicked while the refill pass of a hide is still running (held here) waits for the pass and sorts the labels
 * it gives: every displayed read of the visible cluster in sort order. Before 3.1.5 the sort went out at once with the
 * fit's members only; the pass then discarded it, or (landing after it) left the reads it added unsorted. */
test('a sort clicked while the refill pass runs waits for it and sorts every visible read', async ({ page, server }) => {
  test.setTimeout(300_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 4);
  const largest = [...new Set(Object.values(fitted))].filter(c => c >= 0)
    .sort((a, b) => Object.values(fitted).filter(c => c === b).length - Object.values(fitted).filter(c => c === a).length)[0];
  const fittedMembers = Object.keys(fitted).filter(id => fitted[id] === largest).length;
  const select = page.locator('[data-testid="toolbar-group-sort"] select');
  if (!await select.isVisible()) await page.getByTestId('toolbar-group-toggle-sort').click();
  const mode = (await select.locator('option').evaluateAll(os => os.map(o => (o as HTMLOptionElement).value))).find(v => v.startsWith('occupancy@'))!;
  await select.selectOption(mode);
  let release: (() => Promise<void>) | null = null;
  await page.route('**/api/assign_to_clusters?*', async route => { release = () => route.continue(); });
  const sent: number[] = [];
  const answers: Array<Promise<any>> = [];
  // (The pass's sort warm-ups answer no results: only the sorts the button sent.)
  page.on('response', r => { if (r.url().includes('/api/sort_reads') && !r.url().includes('warm=true')) answers.push(r.json().catch(() => null)); });
  page.on('request', r => {
    if (!r.url().includes('/api/sort_reads') || r.url().includes('warm=true')) return;
    const ids = r.postDataJSON()?.read_ids;
    sent.push(ids ? (Object.values(ids)[0] as string[]).length : -1);
  });
  await showOnly(page, key, [largest]);
  await expect.poll(() => !!release, { timeout: 30_000 }).toBe(true);
  await page.getByTestId('sort-run-button').click();
  // The sort waits (busy) and sends nothing while the pass is out.
  await expect(page.getByTestId('sort-run-button')).toHaveAttribute('aria-busy', 'true');
  await page.waitForTimeout(2000);
  expect(sent).toEqual([]);
  await release!();
  await expect.poll(() => sent.length, { timeout: 60_000 }).toBeGreaterThan(0);
  await expect(page.getByTestId('sort-run-button')).not.toHaveAttribute('aria-busy', 'true', { timeout: 60_000 });
  await expect(page.getByTestId('analysis-progress').getByRole('button', { name: 'Stop refinement' })).toHaveCount(0, { timeout: 60_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
  await page.waitForTimeout(500);
  const after = await page.evaluate(k => {
    const s = window.__FIBERBROWSER_STORE__!.getState() as any;
    const rank = new Map<string, number>((s.readSortOrder[k] ?? []).map((id: string, i: number) => [id, i]));
    const shown: string[] = s.activeReadIds[k] ?? [];
    let inversions = 0;
    for (let i = 1; i < shown.length; i++) if ((rank.get(shown[i - 1]) ?? Infinity) > (rank.get(shown[i]) ?? Infinity)) inversions += 1;
    const a = s.clusterAssignments[k];
    return { shown: shown.length, ranked: shown.filter(id => rank.has(id)).length, inversions,
      members: Object.keys(a).filter(id => s.clusterFocus[k].has(a[id])).length, refilled: !!s.clusterRefillInfo[k]?.written };
  }, key);
  // The display follows the server's full answer (the largest request), not only the browser's stored order.
  const full = (await Promise.all(answers)).filter(Boolean).sort((x, y) =>
    (Object.values(y.results ?? {})[0] as any)?.read_sort_order?.length - (Object.values(x.results ?? {})[0] as any)?.read_sort_order?.length)[0];
  const serverRank = new Map<string, number>(((Object.values(full.results)[0] as any).read_sort_order as string[]).map((id, i) => [id, i]));
  const shownNow: string[] = await page.evaluate(k => [...((window.__FIBERBROWSER_STORE__!.getState() as any).activeReadIds[k] ?? [])], key);
  const serverInversions = shownNow.filter((id, i) => i > 0 && (serverRank.get(shownNow[i - 1]) ?? -1) > (serverRank.get(id) ?? -1)).length;
  const unordered = shownNow.filter(id => !serverRank.has(id)).length;
  console.log('SORT_DURING_PASS', JSON.stringify({ sent, fittedMembers, ...after, serverInversions, unordered }));
  expect(unordered).toBe(0);
  expect(serverInversions).toBe(0);
  expect(after.refilled).toBe(true);
  // The full sort covered the refilled members, not the fit's.
  expect(Math.max(...sent)).toBe(after.members);
  expect(after.members).toBeGreaterThan(fittedMembers);
  expect(after.shown).toBeGreaterThan(fittedMembers);
  expect(after.ranked).toBe(after.shown);
  expect(after.inversions).toBe(0);
});

/** 3.1.5: once the pass of a hide lands, the chosen sort and the projection are sent as warm-ups, exactly the requests
 * the Sort button then sends (so the server's caches it fills are the ones the sort reads); each answers no results. */
test('a landed refill pass warms the chosen sort and the projection with the requests Sort sends', async ({ page, server }) => {
  test.setTimeout(300_000);
  const region = server.defaultRegion!;
  const { key, fitted } = await previewFit(page, server.baseUrl, region, 4);
  // The smallest cluster: a focused part of the working set (a warm-up is only sent for one; sortWarm.ts).
  const smallest = [...new Set(Object.values(fitted))].filter(c => c >= 0)
    .sort((a, b) => Object.values(fitted).filter(c => c === a).length - Object.values(fitted).filter(c => c === b).length)[0];
  const select = page.locator('[data-testid="toolbar-group-sort"] select');
  if (!await select.isVisible()) await page.getByTestId('toolbar-group-toggle-sort').click();
  const mode = (await select.locator('option').evaluateAll(os => os.map(o => (o as HTMLOptionElement).value))).find(v => v.startsWith('occupancy@'))!;
  await select.selectOption(mode);
  type Sent = { url: string; body: string; warm: boolean };
  const sent: Sent[] = [];
  const warmAnswers: Array<Promise<any>> = [];
  page.on('request', r => {
    if (!r.url().includes('/api/sort_reads')) return;
    const warm = r.url().includes('warm=true');
    sent.push({ url: r.url().replace(/[?&]warm=true/, ''), body: r.postData() ?? '', warm });
  });
  page.on('response', r => { if (r.url().includes('/api/sort_reads') && r.url().includes('warm=true')) warmAnswers.push(r.json().catch(() => null)); });
  await showOnly(page, key, [smallest]);
  await expect.poll(() => page.evaluate(k => !!window.__FIBERBROWSER_STORE__!.getState().clusterRefillInfo[k]?.written, key), { timeout: 60_000 }).toBe(true);
  // Both warm-ups (the chosen sort's preview and full requests, then the projection's) are sent and answered.
  await expect.poll(() => sent.filter(s => s.warm && JSON.parse(s.body).sort_by === 'projection').length, { timeout: 60_000 }).toBe(1);
  await expect.poll(async () => (await Promise.all(warmAnswers)).length === sent.filter(s => s.warm).length
    && sent.filter(s => s.warm).length >= 2, { timeout: 120_000 }).toBe(true);
  for (const answer of await Promise.all(warmAnswers)) expect(answer).toEqual({ success: true, warmed: true });
  const warmSent = sent.filter(s => s.warm).map(s => `${s.url}\n${s.body}`);
  // Nothing was applied by the warm-ups.
  const orderBefore = await page.evaluate(k => (window.__FIBERBROWSER_STORE__!.getState() as any).readSortOrder[k] ?? [], key);
  expect(orderBefore).toEqual([]);
  const sortOnce = async (by: string) => {
    await select.selectOption(by);
    const from = sent.length;
    const t0 = Date.now();
    await page.getByTestId('sort-run-button').click();
    await expect.poll(() => sent.length, { timeout: 60_000 }).toBeGreaterThan(from);
    await expect(page.getByTestId('sort-run-button')).not.toHaveAttribute('aria-busy', 'true', { timeout: 120_000 });
    await expect(page.getByTestId('analysis-progress').getByRole('button', { name: 'Stop refinement' })).toHaveCount(0, { timeout: 120_000 });
    const ms = Date.now() - t0;
    const mine = sent.slice(from).filter(s => !s.warm);
    console.log('SORT_WARM', JSON.stringify({ by, ms, requests: mine.length, warmed: mine.filter(s => warmSent.includes(`${s.url}\n${s.body}`)).length }));
    return mine;
  };
  for (const by of [mode, 'projection']) {
    const mine = await sortOnce(by);
    expect(mine.length).toBeGreaterThan(0);
    // The full request (the last one) is exactly a warm-up's.
    expect(warmSent).toContain(`${mine.at(-1)!.url}\n${mine.at(-1)!.body}`);
  }
  const sorted = await page.evaluate(k => ((window.__FIBERBROWSER_STORE__!.getState() as any).readSortOrder[k] ?? []).length, key);
  expect(sorted).toBeGreaterThan(0);
});
