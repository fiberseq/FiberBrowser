/**
 * Quantify over selected hits (HUB_32 P6) on the tracked demo BAM:
 *
 *   a window on the main metaprofile → its card TSV; one selected hit with the same span, bounds "Selected hits (1)" →
 *   the same rows (one hit equals the window); three selected hits (two overlapping) → the card's TSV equals the
 *   headless twin's (POST /api/meta_locus/quantify with hits: same reads, same seeds); each read once (union) → fewer
 *   units; a hit outside the view → every hit reads its own locus (progress bar), exact bp, and still equals the twin;
 *   with the hub on, Compare › Quantify on the same spec gives the same table, and its link opens the panel.
 * The card is the Quantify window panel's (3.1.2 port: the panel replaced the floating card; its rail tile opens it).
 */
import { test, expect, panelButton, HUB_FLAG_E2E_OFF } from './fixtures/server';
import type { Page } from '@playwright/test';
import type { ServerFixture } from './fixtures/server';
import { readFileSync, writeFileSync } from 'node:fs';

test.use({ fixtureBam: 'demo' });

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS;
const MEASURES = ['layer:nuc', 'layer:tf'];

const store = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;
const rows = (tsv: string) => tsv.split('\n').filter(line => line && !line.startsWith('#'));

async function openAt(page: Page, server: ServerFixture) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
    window.sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await page.goto(server.baseUrl);
  await page.waitForLoadState('networkidle');
  const r = server.defaultRegion!;
  const reads = page.waitForResponse(res => res.url().includes('/api/reads/compact'), { timeout: 45_000 }).catch(() => null);
  await page.getByTestId('location-search-input').fill(`${r.chrom}:${r.start}-${r.end}`);
  await page.getByTestId('location-search-submit').click();
  await reads;
  await page.waitForTimeout(1500);
}

async function cardTsv(page: Page, testId = 'quant-host-card'): Promise<string> {
  const host = page.getByTestId(testId);
  await expect(host).toHaveAttribute('data-state', 'ready', { timeout: 90_000 });
  const dl = page.waitForEvent('download');
  await host.getByTestId('quant-tsv').click();
  return readFileSync((await (await dl).path())!, 'utf8');
}

const selectHits = (page: Page, hits: Array<{ id: string; chrom: string; start: number; end: number; label: string }>, datasetId: string) =>
  page.evaluate(([hs, ds]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    st.setSelectedFeatures((hs as any[]).map(h => ({ kind: 'fp-class', source: 'e2e-hits', id: h.id, datasetId: ds, chrom: h.chrom, start: h.start, end: h.end, label: h.label })));
  }, [hits, datasetId] as const);

test('quantify over selected hits: one hit equals the window, three hits equal the headless twin, union, a hit outside the view', async ({ server, page }, info) => {
  test.setTimeout(420_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await openAt(page, server);
  const { chrom, start, end, ds } = await store(page, s => ({ chrom: s.chrom as string, start: s.start as number, end: s.end as number, ds: s.datasets[0].id as string }));
  const at = (f: number) => Math.round(start + (end - start) * f);
  const hits = [
    { id: 'h1', label: 'H1', chrom, start: at(0.40), end: at(0.46) },
    { id: 'h2', label: 'H2', chrom, start: at(0.60), end: at(0.62) },
    { id: 'h3', label: 'H3', chrom, start: at(0.44), end: at(0.50) },
  ];
  const twin = async (hs: typeof hits, extra: Record<string, unknown> = {}) => {
    const r = await page.request.post(`${server.baseUrl}/api/meta_locus/quantify`, {
      data: { hits: hs, spec: { measures: MEASURES, comparison: 'datasets', ...extra } },
    });
    expect(r.ok(), await r.text()).toBe(true);
    return r.json();
  };

  // 1. A plain window over H1's span: the 3.1.2 result.
  await page.evaluate(([c, a, b, ms]) => {
    const st = (window as any).__FIBERBROWSER_STORE__.getState();
    st.setQuantWindow({ chrom: c, from: a, to: b });
    st.updateQuantSpec({ measures: ms, comparison: 'datasets' });
  }, [chrom, hits[0].start, hits[0].end, MEASURES] as const);
  await panelButton(page, 'quantify-window').first().click();
  const host = page.getByTestId('quant-host-card');
  const windowTsv = await cardTsv(page);
  expect(rows(windowTsv).length).toBe(3);

  // 2. One selected hit with that span, bounds "Selected hits (1)": exactly the window's rows.
  await selectHits(page, [hits[0]], ds);
  await expect(host.getByTestId('quant-bounds-hits')).toHaveText('Selected hits (1)');
  await host.getByTestId('quant-bounds').selectOption('hits');
  await expect(host.getByTestId('quant-hits-note')).toContainText('1 hit');
  await expect(host.getByTestId('quant-measures')).toContainText('1 selected hit', { timeout: 60_000 });
  const oneTsv = await cardTsv(page);
  writeFileSync(info.outputPath('window.tsv'), windowTsv);
  writeFileSync(info.outputPath('one_hit.tsv'), oneTsv);
  expect(rows(oneTsv)).toEqual(rows(windowTsv));

  // 3. Three hits (H1 and H3 overlap): the card's TSV equals the headless twin's, same reads and seeds.
  await selectHits(page, hits, ds);
  await expect(host.getByTestId('quant-bounds-hits')).toHaveText('Selected hits (3)');
  await expect(host.getByTestId('quant-measures')).toContainText('3 selected hits', { timeout: 60_000 });
  let last = { card: '', twin: '' };
  await expect.poll(async () => {
    const card = await cardTsv(page);
    const t = await twin(hits);
    last = { card, twin: t.tsv };
    return t.read_source === 'panel' && rows(card).length === 3 && JSON.stringify(rows(card)) === JSON.stringify(rows(t.tsv));
  }, { timeout: 90_000, intervals: [1000, 2000, 3000] }).toBe(true);
  writeFileSync(info.outputPath('three_hits_card.tsv'), last.card);
  writeFileSync(info.outputPath('three_hits_twin.tsv'), last.twin);
  const nOf = (tsv: string) => Number(rows(tsv)[1].split('\t')[4]);
  const nOne = nOf(oneTsv), nThree = nOf(last.card);
  expect(nThree).toBeGreaterThan(nOne);
  if (SHOTS) { await page.waitForTimeout(300); await page.screenshot({ path: `${SHOTS}/p6_card_three_hits.png` }); await host.screenshot({ path: `${SHOTS}/p6_card_three_hits_bounds.png` }); }

  // 4. Each read once over its hits (union): fewer units than read-hit pairs; still the twin's table.
  await host.getByTestId('quant-options').click();
  await host.getByTestId('quant-hit-union').selectOption('union');
  await host.getByTestId('quant-options').click();
  await expect(host.getByTestId('quant-hits-note')).toContainText('per read');
  await expect(host.getByTestId('quant-measures')).toContainText('each read once', { timeout: 60_000 });
  const unionTsv = await cardTsv(page);
  expect(nOf(unionTsv)).toBeLessThan(nThree);
  expect(rows(unionTsv)).toEqual(rows((await twin(hits, { hitUnion: true })).tsv));
  await host.getByTestId('quant-options').click();
  await host.getByTestId('quant-hit-union').selectOption('pairs');
  await host.getByTestId('quant-options').click();

  // 5. A hit just outside the view: every hit reads its own locus (a fresh seeded sample, exact bp), with a progress
  //    bar while they load (slowed here so it can be seen), and the card still equals the twin.
  const outside = { id: 'h4', label: 'H4', chrom, start: end + 40, end: end + 160 };
  await page.route('**/api/reads/compact**', async route => { await new Promise(r => setTimeout(r, 700)); await route.continue(); });
  await selectHits(page, [...hits, outside], ds);
  await expect(host.getByTestId('quant-hit-progress')).toBeVisible({ timeout: 30_000 });
  if (SHOTS) await host.screenshot({ path: `${SHOTS}/p6_hit_progress.png` });
  await expect(host).toHaveAttribute('data-state', 'ready', { timeout: 120_000 });
  await page.unroute('**/api/reads/compact**');
  await expect(host.getByTestId('quant-measures')).toContainText('a fresh sample per hit');
  const outTsv = await cardTsv(page);
  const outTwin = await twin([...hits, outside]);
  writeFileSync(info.outputPath('outside_card.tsv'), outTsv);
  writeFileSync(info.outputPath('outside_twin.tsv'), outTwin.tsv);
  expect(outTwin.hits_in_view).toBe(false);
  expect(rows(outTsv)).toEqual(rows(outTwin.tsv));
  if (SHOTS) await host.screenshot({ path: `${SHOTS}/p6_card_outside_view.png` });

  // 6. The hub (on in this run): Compare › Quantify is the same spec, so the same hits and the same table; its link
  //    goes back to the Quantify window panel beside the reads.
  if (!HUB_FLAG_E2E_OFF) {
    await page.keyboard.press('h');
    const hub = page.getByTestId('hub-workspace');
    await expect(hub).toBeVisible({ timeout: 30_000 });
    await hub.getByTestId('hub-nav-quantify').click();
    await expect(hub.getByTestId('hub-quant-bounds-hits')).toHaveAttribute('aria-pressed', 'true');
    await expect(hub.getByTestId('hub-quant-bounds-hits')).toHaveText('Selected hits (4)');
    await expect(hub.getByTestId('hub-quant-card').getByTestId('quant-measures')).toContainText('a fresh sample per hit', { timeout: 120_000 });
    expect(rows(await cardTsv(page, 'hub-quant-card'))).toEqual(rows(outTwin.tsv));
    await hub.getByTestId('hub-quant-open-panel').click();
    await expect(hub).toHaveCount(0);
    await expect(page.getByTestId('quant-host-card')).toBeVisible();
  }
  expect(errors).toEqual([]);
});
