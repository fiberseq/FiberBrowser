/** Browser gates for the synthetic M1 corpus; restores and saves use the toolbar. */
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Page } from '@playwright/test';
import { test as base, expect, pickRandomPort, startServer, stopServer } from './fixtures/server';
import { openRailTile, pinHubFlag, pinVariantsClassic } from './fixtures/panelActions';

// JSON from an older release deliberately has no dependency on today's TS schema.
type JsonState = Record<string, any>;
const frontendDir = fileURLToPath(new URL('../..', import.meta.url));
const corpusDir = path.resolve(frontendDir, '../../tests/fixtures/sessions');
const exportDir = path.join(frontendDir, 'test-results/session-exports');
const corpus = readdirSync(corpusDir).filter(name => /^301-.*\.json$/.test(name) || name === '30x-graph-differences.json').sort();

// A fixed UI contract: do not derive expected titles from the current registry.
const titles: Record<string, string> = {
  'dataset-layout': 'Layout', colormap: 'Labeling', 'cluster-detail': 'Clusters',
  'cluster-features': 'Rules', 'transcription-state': 'Transcription',
  'footprint-analysis': 'Footprints', 'contact-map': 'Contacts', 'read-stats': 'Read Stats',
  'primer-design': 'Primers', history: 'Tutorial', 'track-browser': 'Tracks',
  'co-accessibility': 'Co-accessibility', annotations: 'Annotations', capture: 'Capture Regions',
  'peak-detection': 'Peak Detection', 'sync-regions': 'Synchronise regions',
  'circular-genome': 'Regions', accessibility: 'NFRs', variants: 'Variants',
  'insertion-lens': 'Insertion lens', 'graph-view': 'Graph view',
  // This corpus kind has no registered standalone panel in the cited build:
  // it retains the generic header, while Differences state has its own bridge.
  differences: 'differences',
};

let bamPath: string;
const test = base.extend({
  server: async ({}, use) => {
    const proc = await startServer(bamPath, await pickRandomPort());
    try { await use({ port: proc.port, baseUrl: proc.baseUrl, bamPath }); }
    finally { await stopServer(proc); }
  },
});

test.beforeAll(() => {
  // Kept for the coordinator's subsequent release replay. /tmp paths are portable
  // on this host and contain no account-specific directories in exported JSON.
  const scratch = mkdtempSync('/tmp/fiberbrowser-session-migration-');
  bamPath = path.join(scratch, 'sample.bam');
  execFileSync(process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python', ['-c', `
import sys, pysam
header = {'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': 'chrT', 'LN': 10000}]}
with pysam.AlignmentFile(sys.argv[1], 'wb', header=header):
    pass
pysam.index(sys.argv[1])
`, bamPath]);
  mkdirSync(exportDir, { recursive: true });
});

async function peakState(page: Page) {
  return page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    return { selectedPeaks: [...s.selectedPeaks].sort((a: any, b: any) => a - b), peakModes: s.peakModes, peaksLocked: s.peaksLocked };
  });
}

function checkPeakOwners(actual: JsonState, legacy: JsonState) {
  expect(actual.selectedPeaks).toEqual(legacy.selectedPeaks);
  expect(actual.peakModes).toEqual(legacy.peakModes);
  expect(actual.peaksLocked).toBe(legacy.peaksLocked);
  for (const [id, node] of Object.entries(legacy.clusterTreeNodes) as [string, JsonState][]) {
    expect(actual.clusterTreeNodes[id]).toMatchObject({ selectedPeakIndices: node.selectedPeakIndices, peakModes: node.peakModes });
  }
  for (const saved of legacy.savedClusters) {
    expect(actual.savedClusters.find((s: JsonState) => s.id === saved.id)).toMatchObject(saved);
  }
}

/**
 * Panels a restore keeps: Co-accessibility moved into Plots in 3.1.0 (its panel restores as a Plots plot); an Insertion
 * lens panel merges into Variants in 3.2.1 (an empty one simply goes, the Variants panel unchanged; variantsMigration.ts).
 */
const livePanels = (panels: JsonState[]) => panels.filter(p => p.contentType !== 'co-accessibility'
  && !(p.contentType === 'insertion-lens' && p.insertionLens == null && p.insertionIdentify == null));

function checkLegacyExport(saved: JsonState, source: JsonState) {
  expect(saved.version).toBe('2.0');
  expect(saved.viewport).toMatchObject(source.viewport);
  const actual = saved.frontend, legacy = source.frontend;
  checkPeakOwners(actual, legacy);
  expect(actual.selectedFeatures).toEqual(legacy.selectedFeatures); // includes one-base insertion stubs
  // Importers can add explicit defaults; every legacy cart field must remain.
  expect(actual.footprintGroups).toMatchObject(legacy.footprintGroups);
  expect(actual.savedNfrVariants).toMatchObject(legacy.savedNfrVariants);
  expect(actual.peakRules).toMatchObject(legacy.peakRules);
  expect(actual.panels.map((p: JsonState) => [p.id, p.contentType])).toEqual(livePanels(legacy.panels).map((p: JsonState) => [p.id, p.contentType]));
  for (const panel of livePanels(legacy.panels)) {
    const restored = actual.panels.find((p: JsonState) => p.id === panel.id);
    // Includes the legacy SNP scan/selection, split rule and graph view state.
    expect(restored).toMatchObject(panel);
  }
  if (legacy.peaksLocked) expect(actual.peaksByRule).toMatchObject(legacy.peaksByRule);
  if (legacy.differencesSession) {
    expect(actual.differencesSession.legacySnapshot.differencesSession).toEqual(legacy.differencesSession);
  }
  for (const [index, snapshot] of legacy.historySnapshots.entries()) {
    const state = actual.historySnapshots[index].state;
    checkPeakOwners(state, snapshot.state);
    expect(state.selectedFeatures).toEqual(snapshot.state.selectedFeatures);
    expect(state.footprintGroups).toMatchObject(snapshot.state.footprintGroups);
    expect(state.savedNfrVariants).toMatchObject(snapshot.state.savedNfrVariants);
    expect(state.peaksByRule).toMatchObject(snapshot.state.peaksByRule);
    expect(state.featureHub.peakSelection.selected).toHaveLength(snapshot.state.selectedPeaks.length);
  }
  if (legacy.historySnapshots.length) expect(actual.historyPointer).toBe(legacy.historyPointer);
  expect(actual.featureHub.peakSelection.selected).toHaveLength(legacy.selectedPeaks.length);
}

for (const name of corpus) test(`${name}: user restore, rendered panels and legacy dual-write`, async ({ page, server }, info) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1600, height: 1100 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear(); sessionStorage.clear();
    localStorage.setItem('fiberbrowser_show_preview_features', 'true');
    // The 3.1.1 behaviour (the 3.2.x escape hatch, hub workspace off): the Find panels restore as panels. On (the 3.2
    // default): the tests below.
    localStorage.setItem('fiberbrowser_hub_workspace_off', 'off');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  const source: JsonState = JSON.parse(readFileSync(path.join(corpusDir, name), 'utf8').replaceAll('/data/sample.bam', bamPath));
  const input = info.outputPath(name);
  writeFileSync(input, JSON.stringify(source));
  let pickerCalls = 0;
  await page.route(/\/api\/pick_file(?:\?|$)/, route => {
    pickerCalls++;
    return route.fulfill({ json: { success: true, path: input, paths: [input] } });
  });
  await page.goto(server.baseUrl);
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
    page.getByTestId('load-file-button').click(),
  ]);
  expect(response.ok()).toBe(true);
  const result = await response.json();
  expect(result.success, JSON.stringify(result)).toBe(true);
  expect(result.results?.datasets_failed ?? []).toEqual([]);
  expect(result.results?.hub_legacy?.problems ?? []).toEqual([]);
  await expect(page.getByTestId('load-file-button')).toBeEnabled();
  expect(pickerCalls).toBe(1);

  const expectedPanels = livePanels(source.frontend.panels).map((p: JsonState) => [p.id, p.contentType]);
  // A session saved with the Co-accessibility panel open: the panel is gone, the Plots builder holds a co-accessibility plot.
  if (source.frontend.panels.some((p: JsonState) => p.contentType === 'co-accessibility')) {
    await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().plotsWorkspace.current.type)).toBe('co-accessibility');
  }
  await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().panels.map((p: JsonState) => [p.id, p.contentType]))).toEqual(expectedPanels);
  await expect(page.locator('[data-analysis-panel-id]')).toHaveCount(livePanels(source.frontend.panels).filter((p: JsonState) => p.contentType !== 'dataset').length);
  await expect(page.getByTestId('panel-header-name')).toHaveCount(source.frontend.panels.filter((p: JsonState) => p.contentType === 'dataset').length);
  for (const panel of livePanels(source.frontend.panels)) {
    if (panel.contentType === 'dataset') {
      const rendered = page.locator(`[data-panel-id="${panel.id}"]`);
      await expect(rendered).toHaveCount(1);
      const title = panel.readSubset ? `${panel.readSubset.label} · Sample A` : 'Sample A';
      await expect(rendered.getByTestId('panel-header-name')).toHaveText(title);
    } else {
      const rendered = page.locator(`[data-analysis-panel-id="${panel.id}"]`);
      await expect(rendered).toHaveAttribute('data-panel-content-type', panel.contentType);
      expect(titles[panel.contentType], `expected title for ${panel.contentType}`).toBeTruthy();
      await expect(rendered.getByTestId(`analysis-panel-header-${panel.contentType}`).locator('span.font-semibold').first()).toHaveText(new RegExp(`^${titles[panel.contentType]}\\s*(?:Preview)?$`));
    }
  }
  await expect.poll(() => peakState(page)).toEqual({ selectedPeaks: source.frontend.selectedPeaks, peakModes: source.frontend.peakModes, peaksLocked: source.frontend.peaksLocked });
  await expect(page.locator('[data-read-track-loading="true"]')).toHaveCount(0, { timeout: 60_000 });
  await expect(page.getByRole('button', { name: 'Dismiss error', exact: true })).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().error)).toBeNull();

  // Save before opening the hub: the exported panel list is still the legacy list.
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const output = path.join(exportDir, name);
  await (await download).saveAs(output);
  const saved = JSON.parse(readFileSync(output, 'utf8'));
  checkLegacyExport(saved, source);
  expect(saved.datasets[0].paths).toEqual([bamPath]);
  await info.attach('new-build-session', { path: output, contentType: 'application/json' });
  await page.screenshot({ path: info.outputPath('restored.png'), fullPage: true });

  if (source.frontend.footprintGroups.length || source.frontend.savedNfrVariants.length) {
    const pins = await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().featureHub.pinned);
    expect(pins).toHaveLength(2);
    expect(pins).toEqual(expect.arrayContaining([
      expect.objectContaining({ cart: 'class', cartId: 'cart-class', typeId: 'fp.class', start: 200, end: 220 }),
      expect.objectContaining({ cart: 'nfr', cartId: 'cart-nfr', typeId: 'nfr.variant', start: 310, end: 370 }),
    ]));
    expect(saved.frontend.featureHub.pinned).toEqual(pins);
    await openRailTile(page, 'feature-hub');
    await expect(page.getByTestId('hub-panel')).toBeVisible();
    for (const kind of ['fp.class', 'nfr.variant']) {
      const row = page.locator(`[data-testid="hub-row"][data-type="${kind}"]`);
      await expect(row).toHaveCount(1);
      await expect(row.getByText('Pinned', { exact: true })).toBeVisible();
    }
    await page.screenshot({ path: info.outputPath('pinned-carts.png'), fullPage: true });
  }
  await expect(page.getByRole('button', { name: 'Dismiss error', exact: true })).toHaveCount(0);
  expect(errors).toEqual([]);
});

/**
 * One selection (HUB_32 P2). A session saved with only a hub selection (featureHub.selected: 3.1.0, and a 3.0.x-era
 * file written before the class selection) opens with it as the one selection (selectedFeatures); 3.0.x's own
 * selectedFeatures (the 301 corpus) opens as itself, its hub view derived. The new file keeps both forms: hub refs
 * in featureHub.selectedFeatures, legacy refs at the top level, and the hub's view in featureHub.selected.
 */
async function restoreFile(page: Page, info: { outputPath: (n: string) => string }, name: string, session: JsonState) {
  const input = info.outputPath(name);
  writeFileSync(input, JSON.stringify(session));
  await page.route(/\/api\/pick_file(?:\?|$)/, route => route.fulfill({ json: { success: true, path: input, paths: [input] } }));
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
    page.getByTestId('load-file-button').click(),
  ]);
  expect((await response.json()).success).toBe(true);
  await expect(page.getByTestId('load-file-button')).toBeEnabled();
  await page.unroute(/\/api\/pick_file(?:\?|$)/);
}

async function saveFile(page: Page, name: string): Promise<JsonState> {
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const output = path.join(exportDir, name);
  await (await download).saveAs(output);
  return JSON.parse(readFileSync(output, 'utf8'));
}

test('one selection: 3.0.x and 3.1.0 hub-only selections open as selectedFeatures and save in both forms', async ({ page, server }, info) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear(); sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  const base: JsonState = JSON.parse(readFileSync(path.join(corpusDir, '301-carts.json'), 'utf8').replaceAll('/data/sample.bam', bamPath));
  await page.goto(server.baseUrl);
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
  const state = () => page.evaluate(() => {
    const s = (window as any).__FIBERBROWSER_STORE__.getState();
    return { refs: s.selectedFeatures.map((f: any) => `${f.kind}|${f.source}|${f.id}|${f.datasetId ?? ''}`).sort(),
      hub: s.featureHub.selected.map((h: any) => `${h.setId}|${h.hitId}`), hasStates: s.featureHub.selected.map((h: any) => h.hasStates !== false) };
  });

  // 3.0.x: its selectedFeatures as they were; the hub's view derived (the provider identities).
  await restoreFile(page, info, '301-carts-one-selection.json', base);
  await expect.poll(async () => (await state()).refs).toEqual(['fp-class|class-job|class_001|sample-a', 'nfr-variant|nfr-job|N1:V1|']);
  expect((await state()).hub).toEqual(['browser:fp-class:class-job|fp-class:class-job:class_001', 'browser:nfr-variant:nfr-job|nfr-variant:nfr-job:N1:V1']);
  const saved30 = await saveFile(page, '301-carts-one-selection.json');
  expect(saved30.frontend.selectedFeatures).toEqual(base.frontend.selectedFeatures);
  expect(saved30.frontend.featureHub.selected.map((h: any) => h.hitId)).toEqual(['fp-class:class-job:class_001', 'nfr-variant:nfr-job:N1:V1']);

  // 3.1.0: only a hub selection (a Find classes family over its legacy ref, and a scan hit without per-read states).
  const classEntry = { setId: 'browser:fp-class:class-job', hitId: 'fp-class:class-job:class_001', typeId: 'fp.class', chrom: 'chrT', start: 200, end: 220,
    anchor: 210, datasets: ['sample-a'], hasStates: true, scores: { prevalence: 0.5 }, legacyRefs: [base.frontend.selectedFeatures[0]] };
  const markEntry = { setId: 'hub:0123456789abcdef:mark', hitId: 'm1', typeId: 'mark.site', chrom: 'chrT', start: 400, end: 420, anchor: 410,
    datasets: ['sample-a'], hasStates: false, label: 'Mark 1' };
  const s310 = { ...base, fiberbrowser_version: '3.1.0', frontend: { ...base.frontend, selectedFeatures: [], historySnapshots: [],
    featureHub: { scans: [], ui: { hiddenSets: [], typeFilter: '', minPrevalence: null, sort: { key: 'locus', dir: 'asc' }, compare: null },
      anchors: [], assocRuns: [], selected: [classEntry, markEntry] } } };
  await restoreFile(page, info, '310-hub-selection.json', s310);
  await expect.poll(async () => (await state()).refs).toEqual(['fp-class|class-job|class_001|sample-a', 'mark-site|hub:0123456789abcdef:mark|m1|']);
  expect(await state()).toMatchObject({ hub: [`${classEntry.setId}|${classEntry.hitId}`, `${markEntry.setId}|${markEntry.hitId}`], hasStates: [true, false] });
  // The selection bar: one class here, the stateless hit under "not here" (not combinable).
  await expect(page.getByTestId('class-chip')).toHaveCount(1);
  await expect(page.getByTestId('class-chip-elsewhere')).toHaveAttribute('title', /not combinable/);
  await page.screenshot({ path: info.outputPath('310-one-selection.png') });
  const saved = await saveFile(page, '310-hub-selection.json');
  expect(saved.frontend.selectedFeatures).toEqual([base.frontend.selectedFeatures[0]]);   // 3.0.x: legacy refs only
  expect(saved.frontend.featureHub.selectedFeatures.map((f: any) => f.id)).toEqual(['class_001', 'm1']);
  expect(saved.frontend.featureHub.selected.map((h: any) => h.hitId)).toEqual(['fp-class:class-job:class_001', 'm1']);   // 3.1.x
  expect(saved.frontend.featureHub.selected[0].scores).toEqual({ prevalence: 0.5 });

  // The 3.2 file opens as the same selection.
  await restoreFile(page, info, '32-reopen.json', saved);
  await expect.poll(async () => (await state()).refs).toEqual(['fp-class|class-job|class_001|sample-a', 'mark-site|hub:0123456789abcdef:mark|m1|']);
  expect(errors).toEqual([]);
});

// ------------------------------------------------------------------------------------------------ 3.2: flag on

const fixturesDir = fileURLToPath(new URL('./fixtures', import.meta.url));
/** Sessions with the Find panels open, from 3.0.x, 3.1.0 and 3.1.1, and the hub tab each lands on (HUB_32 P4b). */
const findSessions = [
  { name: '301-carts.json', file: path.join(corpusDir, '301-carts.json'), tab: 'nfrs', why: 'the right-most of Footprints and NFRs' },
  { name: 'session-3.1.0-find-panels.json', file: path.join(fixturesDir, 'session-3.1.0-find-panels.json'), tab: 'footprints', why: 'the focused (full view) panel' },
  { name: 'session-3.1.1-find-panels.json', file: path.join(fixturesDir, 'session-3.1.1-find-panels.json'), tab: 'nucleosomes', why: 'the right-most nucleosome panel' },
];
const FIND_TYPES = ['footprint-analysis', 'accessibility', 'nucleosomes'];
const st = <T,>(page: Page, fn: (s: any) => T) =>
  page.evaluate(f => new Function('s', `return (${f})(s)`)((window as any).__FIBERBROWSER_STORE__.getState()), fn.toString()) as Promise<T>;

async function restoreFindFile(page: Page, file: string) {
  await page.unroute(/\/api\/pick_file(?:\?|$)/).catch(() => undefined);
  await page.route(/\/api\/pick_file(?:\?|$)/, route => route.fulfill({ json: { success: true, path: file, paths: [file] } }));
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
    page.getByTestId('load-file-button').click(),
  ]);
  const result = await response.json();
  expect(result.success, JSON.stringify(result)).toBe(true);
}

for (const fx of findSessions) test(`hub flag on: ${fx.name} lands in the docked hub at ${fx.tab} (${fx.why}); saves for 3.1.x; re-loads idempotently`, async ({ page, server }, info) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1600, height: 1100 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear(); sessionStorage.clear();
    localStorage.setItem('fiberbrowser_show_preview_features', 'true');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinHubFlag(page, true);  // a hub-only test: the hub on, also in a hub-off run (FIBERBROWSER_E2E_HUB_FLAG=0)
  const source: JsonState = JSON.parse(readFileSync(fx.file, 'utf8').replaceAll('/data/sample.bam', bamPath));
  const input = info.outputPath(fx.name);
  writeFileSync(input, JSON.stringify(source));
  await page.goto(server.baseUrl);
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
  await restoreFindFile(page, input);

  // One docked hub at the tab, never the full window; the Find panels are gone.
  await expect.poll(() => st(page, s => s.featureHub.ui.tab)).toBe(fx.tab);
  const panels = await st(page, s => s.panels.map((p: any) => p.contentType));
  expect(panels.filter((t: string) => FIND_TYPES.includes(t))).toEqual([]);
  expect(panels.filter((t: string) => t === 'feature-hub')).toHaveLength(1);
  await expect(page.getByTestId('hub-panel')).toHaveAttribute('data-hub-mode', 'docked');
  await expect(page.getByTestId('hub-workspace')).toHaveCount(0);
  const type = FIND_TYPES[['footprints', 'nfrs', 'nucleosomes'].indexOf(fx.tab)];
  await expect(page.getByTestId(`hub-tab-${fx.tab}`).locator(`[data-panel-content-type="${type}"]`)).toBeVisible();
  // The other migrated tabs carry a dot.
  const others = [...new Set(source.frontend.panels.filter((p: JsonState) => FIND_TYPES.includes(p.contentType)).map((p: JsonState) => ['footprints', 'nfrs', 'nucleosomes'][FIND_TYPES.indexOf(p.contentType)]))].filter(t => t !== fx.tab);
  expect((await st(page, s => s.featureHub.find?.dots ?? [])).sort()).toEqual(others.sort());

  const nucIds = source.frontend.panels.filter((p: JsonState) => p.contentType === 'nucleosomes').map((p: JsonState) => p.id);
  if (nucIds.length) {
    // Each nucleosome panel is an analysis with its id and settings; the right-most is shown.
    const nuc = await st(page, s => s.featureHub.find.nucleosomes);
    expect(nuc.analyses.map((a: any) => a.id)).toEqual(nucIds);
    expect(nuc.analyses.map((a: any) => a.legacyPanelId)).toEqual(nucIds);
    if (fx.tab === 'nucleosomes') {
      expect(nuc.active).toBe(nucIds[nucIds.length - 1]);
      await expect(page.getByTestId('hub-nuc-analysis')).toHaveAttribute('data-analysis-id', nucIds[nucIds.length - 1]);
    }
    for (const [id, cfg] of source.frontend.panels.filter((p: JsonState) => p.nucleosomes).map((p: JsonState) => [p.id, p.nucleosomes])) {
      expect(nuc.analyses.find((a: any) => a.id === id).config).toEqual(cfg);
    }
  }
  if (source.frontend.featureHub?.selected?.length) {
    // The 3.1.1 geometry selection and association run still name a listed analysis's set. (The fixture's selection is
    // the hub's alone: with a class selection too, that one wins on load, HUB_32 P2.)
    const sets = nucIds.map((id: string) => `browser:nuc-geometry:${id}`);
    const hub = await st(page, s => ({ selected: s.featureHub.selected.map((x: any) => x.setId), runs: s.featureHub.assocRuns.map((r: any) => r.definition.a.setId) }));
    expect(sets).toEqual(expect.arrayContaining(hub.selected));
    expect(sets).toEqual(expect.arrayContaining(hub.runs));
    expect(hub.selected).toHaveLength(1);
    expect(hub.runs).toHaveLength(1);
  }
  if (source.frontend.hiddenStripPanels?.includes('feature-hub')) {
    // The hidden hub tile is shown again, and the restore says so.
    expect(await st(page, s => [...s.hiddenStripPanels])).not.toContain('feature-hub');
    await expect(page.getByTestId('hub-find-notice').first()).toContainText('The Feature hub tile was hidden: it is shown again');
  }
  await page.screenshot({ path: info.outputPath('hub-migrated.png') });

  // Saved for 3.1.x: the hub, plus a legacy panel of the active Find tab right after it.
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const output = path.join(exportDir, `hub-${fx.name}`);
  await (await download).saveAs(output);
  const saved = JSON.parse(readFileSync(output, 'utf8'));
  const savedPanels = saved.frontend.panels.map((p: JsonState) => [p.contentType, p.hubLegacy ?? false]);
  const at = savedPanels.findIndex((p: [string, boolean]) => p[0] === 'feature-hub');
  expect(savedPanels[at + 1]).toEqual([type, true]);
  expect(savedPanels.filter((p: [string, boolean]) => FIND_TYPES.includes(p[0]))).toHaveLength(1);
  if (fx.tab === 'nucleosomes') expect(saved.frontend.panels[at + 1].id).toBe(nucIds[nucIds.length - 1]);
  expect(saved.frontend.featureHub.find).toBeTruthy();

  // Loading that save again here merges the legacy panel back: the same hub, the same analyses.
  const before = await st(page, s => JSON.stringify({ tab: s.featureHub.ui.tab, find: s.featureHub.find?.nucleosomes ?? null }));
  await restoreFindFile(page, output);
  await expect.poll(() => st(page, s => s.panels.filter((p: any) => p.contentType === 'feature-hub').length)).toBe(1);
  expect(await st(page, s => s.panels.filter((p: any) => ['footprint-analysis', 'accessibility', 'nucleosomes'].includes(p.contentType)).length)).toBe(0);
  expect(await st(page, s => JSON.stringify({ tab: s.featureHub.ui.tab, find: s.featureHub.find?.nucleosomes ?? null }))).toBe(before);
  await expect(page.getByTestId('hub-workspace')).toHaveCount(0);
  expect(errors).toEqual([]);
});

// ------------------------------------------------------------------------------------------------ 3.2.1: one Variants panel

const SHOTS = process.env.FIBERBROWSER_E2E_SHOTS?.trim();
/** Sessions with the Variants and Insertion lens panels open (3.1.1, 3.2.0 with a graph view and the graph Quantify card),
 * and where each lands (design §5.1): the focused panel's tab, the other panels' tabs dotted. */
const variantsSessions = [
  { name: '311-variants-lens.json', tab: 'inspect', view: 'reads', dots: ['find'], why: 'the focused lens panel', shot: 'v2_02_migrated_lens_inspect_reads.png' },
  { name: '320-variants-lens-graph.json', tab: 'genotype', view: 'reads', dots: ['compare', 'inspect'], why: 'the focused Variants panel on Combinations',
    shot: 'v2_01_migrated_320_one_panel_dots.png' },
];

for (const fx of variantsSessions) test(`variants: ${fx.name} opens one Variants panel at ${fx.tab} (${fx.why}), dots ${fx.dots.join('+')}; saves the 3.2.0 lens panel; re-loads idempotently`, async ({ page, server }, info) => {
  test.setTimeout(180_000);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear(); sessionStorage.clear();
    localStorage.setItem('fiberbrowser_show_preview_features', 'true');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  // (The hub flag is the run's: this migration does not depend on it.)
  const source: JsonState = JSON.parse(readFileSync(path.join(corpusDir, fx.name), 'utf8').replaceAll('/data/sample.bam', bamPath));
  const input = info.outputPath(fx.name);
  writeFileSync(input, JSON.stringify(source));
  await page.goto(server.baseUrl);
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
  await restoreFindFile(page, input);

  // One Variants panel (the lens panel merged), at the tab of the focused panel; the other tabs dotted.
  const kinds = (ps: JsonState[]) => ps.map(p => p.contentType);
  const expectedKinds = kinds(source.frontend.panels).filter((t: string) => t !== 'insertion-lens');
  await expect.poll(() => st(page, s => s.panels.map((p: any) => p.contentType))).toEqual(expectedKinds);
  const v = await st(page, s => s.panels.find((p: any) => p.contentType === 'variants'));
  expect(v.id).toBe('panel-variants');
  expect(v.variants).toMatchObject({ tab: fx.tab, inspect: { view: fx.view }, focus: { kind: 'sv', id: 'I:400:70', datasetId: 'sample-a' } });
  expect([...v.variants.dots].sort()).toEqual(fx.dots);
  expect(v.insertionLens).toMatchObject({ ref: 400, len: 70 });
  if (source.frontend.graphQuant) expect(v.variants.compare.graph).toEqual(source.frontend.graphQuant.open);
  // The full view followed the focused panel to the merged one.
  expect(await st(page, s => s.fullViewPanelId)).toBe('panel-variants');
  const body = page.getByTestId('variants-panel');
  await expect(body).toHaveAttribute('data-tab', fx.tab);
  await expect(body).toHaveAttribute('data-dots', fx.dots.join(' '));
  for (const d of fx.dots) await expect(page.locator(`[data-analysis-panel-id="panel-variants"] [data-analysis-tab="${d}"]`)).toContainText('•');
  await expect(page.locator(`[data-analysis-panel-id="panel-variants"] [data-analysis-tab="${fx.tab}"]`)).not.toContainText('•');
  if (fx.tab === 'inspect') await expect(page.getByTestId('variants-focus')).toBeVisible();
  await page.screenshot({ path: info.outputPath('variants-migrated.png') });
  if (SHOTS) { mkdirSync(SHOTS, { recursive: true }); await page.screenshot({ path: path.join(SHOTS, fx.shot) }); }

  // Saved: the 3.2.1 layout stamp, and for 3.2.0 readers the insertion as a minimized lens panel right after Variants.
  const download = page.waitForEvent('download');
  await page.getByTestId('save-session-button').click();
  const output = path.join(exportDir, `variants-${fx.name}`);
  await (await download).saveAs(output);
  const saved = JSON.parse(readFileSync(output, 'utf8'));
  expect(saved.frontend.variantsLayout).toBe('tabs');
  const savedKinds = saved.frontend.panels.map((p: JsonState) => [p.contentType, p.variantsLegacy ?? false, p.collapsed]);
  const at = savedKinds.findIndex((p: unknown[]) => p[0] === 'variants');
  expect(savedKinds[at + 1]).toEqual(['insertion-lens', true, true]);
  expect(savedKinds.filter((p: unknown[]) => p[0] === 'insertion-lens')).toHaveLength(1);
  expect(saved.frontend.panels[at].insertionLens).toBeUndefined();
  expect(saved.frontend.panels[at + 1].insertionLens).toMatchObject({ ref: 400, len: 70 });

  // Loading that save again (the 3.2.0 shape) merges the lens panel back: the same one panel, tab, dots and lens.
  const before = await st(page, s => JSON.stringify(s.panels.map((p: any) => [p.id, p.contentType, p.variants?.tab, p.variants?.dots, p.insertionLens?.ref])));
  await restoreFindFile(page, output);
  await expect.poll(() => st(page, s => s.panels.filter((p: any) => p.contentType === 'insertion-lens').length)).toBe(0);
  expect(await st(page, s => JSON.stringify(s.panels.map((p: any) => [p.id, p.contentType, p.variants?.tab, p.variants?.dots, p.insertionLens?.ref])))).toBe(before);

  // The retired lens opener (⌘K "Insertion lens", links, scripts) still lands in this panel at Inspect › Reads.
  await page.evaluate(() => (window as any).__FIBERBROWSER_STORE__.getState().openAnalysisPanel('insertion-lens'));
  await expect.poll(() => st(page, s => s.panels.filter((p: any) => p.contentType === 'variants').map((p: any) => [p.variants.tab, p.variants.inspect?.view]))).toEqual([['inspect', 'reads']]);
  expect(await st(page, s => s.panels.some((p: any) => p.contentType === 'insertion-lens'))).toBe(false);
  // Visiting a dotted tab clears its dot.
  if (fx.dots.includes('find')) {
    await page.locator('[data-analysis-panel-id="panel-variants"] [data-analysis-tab="find"]').click();
    await expect.poll(() => st(page, s => s.panels.find((p: any) => p.contentType === 'variants').variants.dots ?? [])).not.toContain('find');
  }
  await expect(page.getByRole('button', { name: 'Dismiss error', exact: true })).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('variants classic layout: no merge (the 3.1.1 file opens as 3.2.0 shows it, both panels)', async ({ page, server }, info) => {
  test.setTimeout(120_000);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.clear(); sessionStorage.clear();
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });
  await pinVariantsClassic(page, true);
  const source: JsonState = JSON.parse(readFileSync(path.join(corpusDir, '311-variants-lens.json'), 'utf8').replaceAll('/data/sample.bam', bamPath));
  const input = info.outputPath('311-classic.json');
  writeFileSync(input, JSON.stringify(source));
  await page.goto(server.baseUrl);
  await page.waitForFunction(() => Boolean((window as any).__FIBERBROWSER_STORE__?.getState().chroms.length));
  await restoreFindFile(page, input);
  await expect.poll(() => st(page, s => s.panels.map((p: any) => [p.id, p.contentType])))
    .toEqual(source.frontend.panels.map((p: JsonState) => [p.id, p.contentType]));
  expect(await st(page, s => s.panels.find((p: any) => p.contentType === 'variants').variants.tab)).toBe('svs');
  await expect(page.locator('[data-analysis-panel-id="panel-insertion-lens"]')).toHaveCount(1);
  expect(errors).toEqual([]);
});
