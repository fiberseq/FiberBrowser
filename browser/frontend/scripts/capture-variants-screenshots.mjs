#!/usr/bin/env node
/**
 * Screenshots for the Variants page (docs/workflows/variants.md): Find, Inspect (Reads, Evidence, Sequence, Graph, a
 * SNP), Genotype, Compare, the hub's Combinations, a migrated 3.2.0 session and the classic layout. Starts its own
 * throwaway servers (browser.py from the repository root) on --port with a scratch HOME and scratch settings, so
 * ~/.fiberhmm is never read or written, and stops them again (by the pid it started).
 *
 *   cd browser/frontend
 *   node scripts/capture-variants-screenshots.mjs --port PORT [--python PY] [--out DIR] [--only a,b] [--raw DIR]
 *
 * The synthetic shots use the test fixtures only (tests/make_snp_sv_demo_bam.py: a 1.5 kb deletion, a 400 bp insertion
 * and two SNPs, with a ~60% renamed subset as a second dataset; tests/insertion_fixtures.py for the migrated session),
 * named "Sample A" and "Sample B". No reference FASTA is loaded for them.
 *
 * The graph shots (Find on an aligned + lifted pair, Inspect › Graph, Reads + Graph, the graph card in Compare) need a
 * graph helper, a graph package, a lifted BAM with its lift manifest, the sample's aligned BAM and the target FASTA:
 *
 *   --graph-helper PATH --graph-package DIR --lift-bam BAM --lift-map JSON --native-bam BAM --fasta FASTA
 *
 * They are skipped without them. Their datasets are shown as "Sample A · aligned" and "Sample A · lifted", and before
 * every shot the page's text, inputs and titles are scrubbed of the input files' names, home folders, absolute paths
 * and laboratory sample IDs; a shot whose page still shows one of them is not written.
 *
 * Each shot is optional: a failure is logged as FAILED and the next one runs; the exit status is 1 if any failed.
 * PNGs are compressed to 1600 px and 256 colours (Pillow; --no-compress keeps the 2x originals).
 */
import { chromium } from '@playwright/test';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { spawn, spawnSync } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, '../../..');
const opts = { port: null, out: path.resolve(repo, 'docs/images'), only: null, raw: null, python: process.env.FIBERBROWSER_TEST_PYTHON || 'python3',
  compress: true, graphHelper: null, graphPackage: null, liftBam: null, liftMap: null, nativeBam: null, fasta: null };
for (let i = 2; i < process.argv.length; i++) {
  const a = process.argv[i];
  const next = () => process.argv[++i];
  if (a === '--port') opts.port = Number(next());
  else if (a === '--out') opts.out = path.resolve(next());
  else if (a === '--only') opts.only = new Set(next().split(','));
  else if (a === '--raw') opts.raw = path.resolve(next());
  else if (a === '--python') opts.python = next();
  else if (a === '--no-compress') opts.compress = false;
  else if (a === '--graph-helper') opts.graphHelper = path.resolve(next());
  else if (a === '--graph-package') opts.graphPackage = path.resolve(next());
  else if (a === '--lift-bam') opts.liftBam = path.resolve(next());
  else if (a === '--lift-map') opts.liftMap = path.resolve(next());
  else if (a === '--native-bam') opts.nativeBam = path.resolve(next());
  else if (a === '--fasta') opts.fasta = path.resolve(next());
  else throw new Error(`Unknown option ${a}`);
}
if (!opts.port) throw new Error('--port is required');
const GRAPH = [opts.graphHelper, opts.graphPackage, opts.liftBam, opts.liftMap, opts.nativeBam, opts.fasta].every(p => p && existsSync(p));

const SYNTHETIC = ['find-pooled', 'find-folds', 'find-row-menu', 'inspect-reads', 'inspect-evidence', 'inspect-sequence', 'inspect-graph-empty',
  'inspect-snp', 'genotype', 'genotype-split', 'compare-native', 'compare-handoffs', 'hub-combinations', 'classic', 'rail'];
const GRAPH_SHOTS = ['find-aligned-lifted', 'inspect-reads-graph', 'inspect-graph', 'compare-graph'];
const wanted = name => !opts.only || opts.only.has(name);

const sleep = ms => new Promise(r => setTimeout(r, ms));
const work = mkdtempSync(path.join(os.tmpdir(), 'fb-variants-capture-'));
const base = `http://127.0.0.1:${opts.port}`;
const written = [];
let failed = 0;
/** Names that must never show: the input files' stems (taken from the arguments at run time). */
const privateNames = [opts.liftBam, opts.nativeBam, opts.liftMap].filter(Boolean).map(p => path.basename(p).replace(/\.(bam|json)$/i, ''))
  .flatMap(stem => [stem, stem.split('.')[0], stem.replace(/[._]/g, '_')]).filter(s => s.length >= 5);

// ── Data ────────────────────────────────────────────────────────────────────────────────────────────────────────────
const COPY_SCRIPT = `
import sys, zlib, pysam
src, out = sys.argv[1], sys.argv[2]
with pysam.AlignmentFile(src) as bam, pysam.AlignmentFile(out, 'wb', template=bam) as dst:
    for r in bam.fetch(until_eof=True):
        if zlib.crc32(r.query_name.encode()) % 10 >= 6:
            continue
        r.query_name = 'b_' + r.query_name
        dst.write(r)
pysam.index(out)
`;
function run(args, what) {
  const r = spawnSync(opts.python, args, { cwd: repo, encoding: 'utf-8' });
  if (r.status !== 0) throw new Error(`${what} failed:\n${r.stderr}`);
  return r.stdout;
}
// Named as the docs show them (the first dataset's label is its file name).
const sampleA = path.join(work, 'Sample A.bam');
const sampleB = path.join(work, 'Sample B.bam');
run([path.join(repo, 'tests', 'make_snp_sv_demo_bam.py'), sampleA], 'the synthetic SNP + SV BAM');
run(['-c', COPY_SCRIPT, sampleA, sampleB], 'the second dataset');
const insDir = path.join(work, 'insertion');
mkdirSync(insDir);
run([path.join(repo, 'tests', 'insertion_fixtures.py'), insDir], 'the synthetic insertion BAM');

// ── Servers ─────────────────────────────────────────────────────────────────────────────────────────────────────────
function serve(args, extraEnv = {}) {
  const scratch = mkdtempSync(path.join(work, 'server-'));
  const dead = 'http://127.0.0.1:9';
  const proc = spawn(opts.python, ['browser.py', '-p', String(opts.port), '--copilot', 'off', '--no-open', '--no-token', ...args], {
    cwd: repo,
    stdio: ['ignore', 'ignore', 'ignore'],
    env: {
      ...process.env, ...extraEnv, HOME: path.join(scratch, 'home'), FIBERBROWSER_NO_OPEN: '1', FIBERBROWSER_NO_UPDATE_CHECK: '1',
      FIBERBROWSER_PORT_MIN: String(opts.port), FIBERBROWSER_PORT_MAX: String(opts.port),
      FIBERBROWSER_SETTINGS: path.join(repo, 'tests', '__no_user_settings__.json'),
      FIBERBROWSER_APP_SETTINGS: path.join(scratch, 'app_settings.json'),
      FIBERBROWSER_RUNTIME_FILE: path.join(scratch, 'runtime.json'),
      FIBERBROWSER_LIBRARY: path.join(scratch, 'library.json'), FIBERBROWSER_JOBS_DIR: path.join(scratch, 'jobs'),
      FIBERBROWSER_QC_CACHE_DIR: path.join(scratch, 'qc_cache'),
      FIBERBROWSER_LIBRARY_NO_STARTUP_SCAN: '1', FIBERBROWSER_UPLOAD_DIR: path.join(scratch, 'uploads'),
      FIBERBROWSER_REGION_CATALOG_DIR: path.join(scratch, 'regions'),
      FIBERBROWSER_PREFERENCES: path.join(scratch, 'preferences.json'),
      FIBERBROWSER_RECENT_GENOMES: path.join(scratch, 'recent_genomes.json'),
      HTTPS_PROXY: dead, HTTP_PROXY: dead, https_proxy: dead, http_proxy: dead,
      NO_PROXY: '127.0.0.1,localhost', no_proxy: '127.0.0.1,localhost',
    },
  });
  console.log(`server pid ${proc.pid} on ${opts.port}`);
  return proc;
}
async function ready() {
  for (let i = 0; i < 180; i++) {
    try { if ((await fetch(`${base}/api/version`)).ok) return; } catch { /* starting */ }
    await sleep(1000);
  }
  throw new Error('server did not start');
}
async function stop(proc) {
  if (proc.exitCode === null) proc.kill('SIGTERM');
  for (let i = 0; i < 30 && proc.exitCode === null; i++) await sleep(500);
  if (proc.exitCode === null) proc.kill('SIGKILL');
  console.log(`server pid ${proc.pid} stopped`);
}
const post = async (route, body) => (await fetch(`${base}${route}`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body ?? {}) })).json();

// ── Pages and shots ─────────────────────────────────────────────────────────────────────────────────────────────────
async function newPage(browser, url) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2, acceptDownloads: true });
  const page = await ctx.newPage();
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    try {
      if (!sessionStorage.getItem('fb-capture-kept')) { localStorage.clear(); sessionStorage.setItem('fb-capture-kept', '1'); }
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
      localStorage.setItem('fiberbrowser_show_preview_features', 'true');
    } catch { /* private mode */ }
  });
  await page.goto(url);
  await page.waitForFunction(() => Boolean(window.__FIBERBROWSER_STORE__), null, { timeout: 60_000 });
  await page.getByTestId('panel-rail-coach-dismiss').click({ timeout: 3000 }).catch(() => {});
  return page;
}
const store = (page, fn) => page.evaluate(f => new Function('s', `return (${f})(s)`)(window.__FIBERBROWSER_STORE__.getState()), fn.toString());

async function settle(page, ms = 1200) {
  await page.waitForLoadState('networkidle', { timeout: 20_000 }).catch(() => {});
  await page.waitForFunction(() => !document.querySelector('[data-read-track-loading="true"]'), null, { timeout: 90_000 }).catch(() => {});
  await sleep(ms);
}

/** Scrub file names, paths and sample IDs from the page's text, inputs and titles; return what still shows. */
async function scrub(page) {
  return page.evaluate(({ names, home }) => {
    const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const rules = [...names.map(n => [new RegExp(esc(n), 'gi'), 'Sample A']),
      [new RegExp(esc(home), 'g'), '~'], [/(?:\/Users|\/home|\/private\/var|\/private\/tmp|\/var\/folders)\/[^\s"'<>]*/g, '~/data'],
      [/(?<![A-Za-z0-9])PS0\d+(?![A-Za-z0-9])/gi, 'Sample A']];
    const fix = s => rules.reduce((out, [re, to]) => out.replace(re, to), s);
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) { const v = fix(n.nodeValue); if (v !== n.nodeValue) n.nodeValue = v; }
    for (const el of document.querySelectorAll('input, textarea')) { const v = fix(el.value); if (v !== el.value) el.value = v; }
    for (const el of document.querySelectorAll('[title]')) el.setAttribute('title', fix(el.getAttribute('title')));
    const text = `${document.body.innerText}\n${[...document.querySelectorAll('[title]')].map(e => e.getAttribute('title')).join('\n')}`;
    return [...names, home].filter(n => n && text.toLowerCase().includes(n.toLowerCase()))
      .concat(/(?<![A-Za-z0-9])PS0\d+/i.test(text) ? ['a sample ID'] : [], /\/Users\/|\/home\//.test(text) ? ['a home folder'] : []);
  }, { names: privateNames, home: os.homedir() });
}

async function shoot(page, rel, clip) {
  const left = await scrub(page);
  if (left.length) throw new Error(`the page still shows ${left.length} private name(s); not written`);
  const file = path.join(opts.out, rel);
  mkdirSync(path.dirname(file), { recursive: true });
  await page.mouse.move(2, 450);
  await page.screenshot({ path: file, animations: 'disabled', ...(clip ? { clip } : {}) });
  if (opts.raw) { mkdirSync(opts.raw, { recursive: true }); copyFileSync(file, path.join(opts.raw, path.basename(file))); }
  written.push(file);
  console.log(`  wrote ${rel}`);
}

async function shot(name, fn) {
  if (!wanted(name)) return;
  console.log(`shot ${name}`);
  try { await fn(); } catch (e) { failed++; console.log(`  FAILED ${name}: ${String(e.message).split('\n')[0]}`); }
}

async function variantsAt(page, tab, extra = {}) {
  const panel = page.locator('[data-panel-content-type="variants"]').first();
  if (!(await panel.count())) await page.evaluate(() => window.__FIBERBROWSER_STORE__.getState().openAnalysisPanel('variants'));
  await panel.waitFor({ state: 'visible', timeout: 30_000 });
  await panel.locator(`[data-analysis-tab="${tab}"]`).first().click();
  if (extra.kind) await panel.locator(`[data-variants-kind="${extra.kind}"]`).click();
  if (extra.view) await page.getByTestId(`variants-inspect-view-${extra.view}`).click();
  return panel;
}

async function closeExtras(page) {
  await page.keyboard.press('Escape');
  if (await page.getByTestId('hub-workspace').count()) await page.keyboard.press('Escape');
  const close = page.getByTestId('split-panel-close-all').first();
  if (await close.count()) await close.click().catch(() => {});
}

const browser = await chromium.launch();
try {
  // ── The synthetic SNP + SV data: two aligned datasets ─────────────────────────────────────────────────────────────
  if (SYNTHETIC.some(wanted)) {
    const server = serve(['-b', sampleA]);
    try {
      await ready();
      const r = await post('/api/datasets/add', { path: sampleB, label: 'Sample B' });
      if (!r.success) throw new Error(`could not add Sample B: ${JSON.stringify(r).slice(0, 200)}`);
      const page = await newPage(browser, `${base}/?chr=chrSV&start=8000&end=16000`);
      await page.waitForFunction(() => window.__FIBERBROWSER_STORE__.getState().datasets.length === 2, null, { timeout: 60_000 });
      await settle(page, 2000);
      const ins = page.locator('[data-testid="variants-sv"][data-sv^="I:"]');

      await shot('rail', async () => {
        await settle(page);
        const rail = page.getByTestId('panel-rail');
        const box = await rail.boundingBox();
        await shoot(page, 'variants/rail.png', { x: box.x - 4, y: box.y, width: box.width + 8, height: Math.min(box.height, 900 - box.y) });
      });

      // Find: Scan SNPs, the pooled table, the insertion and a SNP ticked (the footer).
      try {
        await variantsAt(page, 'find');
        // The synthetic reads are ~19 deep at the SNPs: Filters ▸ Depth ≥ 10 (the default is 20).
        await page.getByTestId('variants-filters-fold-toggle').click();
        await page.getByTestId('variants-min-depth').fill('10');
        await page.getByTestId('variants-min-depth').press('Tab');
        await page.getByTestId('variants-filters-fold-toggle').click();
        await page.getByTestId('variants-scan').click();
        await page.getByTestId('variants-row').first().waitFor({ timeout: 120_000 });
        await ins.waitFor({ timeout: 60_000 });
      } catch (e) {
        if (opts.raw) { mkdirSync(opts.raw, { recursive: true }); await page.screenshot({ path: path.join(opts.raw, 'FAILED-find.png') }); }
        throw e;
      }
      await ins.getByTestId('find-delta-q').waitFor({ timeout: 120_000 }).catch(() => {});
      await shot('find-pooled', async () => {
        await ins.getByTestId('variants-sv-select').check();
        await page.getByTestId('variants-row').first().getByTestId('variants-find-select').check();
        await settle(page);
        await shoot(page, 'variants/find-pooled.png');
      });
      await shot('find-folds', async () => {
        await page.getByTestId('variants-filters-fold-toggle').click();
        await page.getByTestId('variants-evidence-toggle').click();
        await settle(page, 600);
        await shoot(page, 'variants/find-filters-evidence.png');
        await page.getByTestId('variants-filters-fold-toggle').click();
        await page.getByTestId('variants-evidence-toggle').click();
      });
      await shot('find-row-menu', async () => {
        await ins.getByTestId('variants-find-row-menu').click();
        await page.getByTestId('variants-find-menu').waitFor();
        await sleep(400);
        await shoot(page, 'variants/find-row-menu.png');
        await page.keyboard.press('Escape');
        if (await page.getByTestId('variants-find-menu').count()) await page.mouse.click(700, 880);
      });

      // Inspect: a click on the insertion's row (Reads: the lens), then Evidence, Sequence and Graph.
      await shot('inspect-reads', async () => {
        await variantsAt(page, 'find');
        await ins.getByTestId('variants-sv-name').click();
        await page.getByTestId('insertion-lens-carriers').waitFor({ timeout: 120_000 });
        await page.getByTestId('variants-card-carrier-counts').first().filter({ hasText: 'confirmed' }).waitFor({ timeout: 120_000 });
        await settle(page);
        await shoot(page, 'variants/inspect-reads.png');
      });
      await shot('inspect-evidence', async () => {
        await page.getByTestId('variants-inspect-view-evidence').click();
        await page.getByTestId('variants-inspect-evidence').getByTestId('difference-inspector').waitFor({ timeout: 60_000 });
        await page.getByTestId('variants-sv-linkage').click();
        await page.getByTestId('variants-sv-linkage-result').or(page.getByTestId('variants-evidence-linkage').getByRole('status')).first().waitFor({ timeout: 60_000 }).catch(() => {});
        await settle(page);
        await shoot(page, 'variants/inspect-evidence.png');
      });
      await shot('inspect-sequence', async () => {
        await page.getByTestId('variants-inspect-view-sequence').click();
        await page.getByTestId('variants-sequence-input').waitFor({ timeout: 30_000 });
        await settle(page);
        await shoot(page, 'variants/inspect-sequence.png');
      });
      await shot('inspect-graph-empty', async () => {
        await page.getByTestId('variants-inspect-view-graph').click();
        const title = page.getByTestId('variants-inspect-graph-empty-title');
        await title.waitFor({ timeout: 30_000 });
        await page.waitForFunction(() => !/Looking/.test(document.querySelector('[data-testid="variants-inspect-graph-empty-title"]')?.textContent ?? 'Looking'), null, { timeout: 60_000 });
        await settle(page);
        await shoot(page, 'variants/inspect-graph-empty.png');
      });
      await shot('inspect-snp', async () => {
        await variantsAt(page, 'find', { kind: 'snps' });
        await page.getByTestId('variants-row').first().locator('[data-testid="variants-find-name"]').click();
        const focus = page.getByTestId('variants-snp-focus');
        await focus.waitFor({ timeout: 60_000 });
        await page.getByTestId('variants-inspect-view-reads').click().catch(() => {});
        await focus.getByTestId('variants-snp-find-linked').click().catch(() => {});
        await focus.getByTestId('variants-snp-linked').waitFor({ timeout: 60_000 }).catch(() => {});
        await settle(page);
        await shoot(page, 'variants/inspect-snp.png');
        await variantsAt(page, 'find', { kind: 'all' });
      });

      // Genotype: the ticked insertion and SNP; then Split into panels… with two groups.
      await shot('genotype', async () => {
        await variantsAt(page, 'find');
        await page.getByTestId('variants-to-genotype').click();
        await page.locator('[data-testid="variants-combo"][data-kind="combo"]').nth(1).waitFor({ timeout: 120_000 });
        await settle(page);
        await shoot(page, 'variants/genotype.png');
      });
      await shot('genotype-split', async () => {
        await variantsAt(page, 'genotype');
        const ticks = page.getByTestId('variants-genotype-tick');
        await ticks.first().waitFor({ timeout: 60_000 });
        for (let i = 0; i < await ticks.count(); i++) {
          if (i < 2 && !(await ticks.nth(i).isChecked())) await ticks.nth(i).check();
          if (i >= 2 && (await ticks.nth(i).isChecked())) await ticks.nth(i).uncheck();
        }
        await page.getByTestId('variants-combos-split').click();
        await page.getByTestId('variant-split-open').click({ timeout: 30_000 });
        await page.waitForFunction(() => window.__FIBERBROWSER_STORE__.getState().panels.filter(p => p.readSubset).length >= 2, null, { timeout: 60_000 });
        await settle(page, 2500);
        await shoot(page, 'variants/genotype-split.png');
        await page.getByTestId('split-panel-close-all').first().click();
        await page.waitForFunction(() => !window.__FIBERBROWSER_STORE__.getState().panels.some(p => p.readSubset), null, { timeout: 30_000 });
      });

      // Compare: the insertion's row menu › Compare ›, the docked card; then its hand-offs.
      await shot('compare-native', async () => {
        await variantsAt(page, 'find');
        await ins.getByTestId('variants-find-row-menu').click();
        await page.getByTestId('variants-find-compare').click();
        await page.locator('[data-testid="variant-quant-card"][data-state="ready"]').waitFor({ timeout: 180_000 });
        await settle(page, 1500);
        await shoot(page, 'variants/compare-native.png');
      });
      await shot('compare-handoffs', async () => {
        await page.getByTestId('variants-compare-handoffs').scrollIntoViewIfNeeded();
        await settle(page, 800);
        await shoot(page, 'variants/compare-handoffs.png');
      });

      // The hub's Combinations of the selection (the insertion and the SNP).
      await shot('hub-combinations', async () => {
        await variantsAt(page, 'find');
        // A split by an SV takes it out of the selection when the split closes: tick the insertion again.
        if (!(await ins.getByTestId('variants-sv-select').isChecked())) await ins.getByTestId('variants-sv-select').check();
        await page.getByTestId('variants-to-hub').click();
        const hub = page.getByTestId('hub-workspace');
        await hub.waitFor({ timeout: 30_000 });
        await hub.getByTestId('hub-nav-combos').click();
        await hub.getByTestId('hub-tab-combos').getByTestId('hub-combo-row').nth(1).waitFor({ timeout: 180_000 });
        await settle(page, 1500);
        await shoot(page, 'variants/hub-combinations.png');
        await page.keyboard.press('Escape');
      });
      await page.context().close();

      // The classic layout (?variants_classic=1): 3.2.0's panels, for one release.
      await shot('classic', async () => {
        const classic = await newPage(browser, `${base}/?chr=chrSV&start=8000&end=16000&variants_classic=1`);
        await settle(classic, 2000);
        await classic.evaluate(() => window.__FIBERBROWSER_STORE__.getState().openAnalysisPanel('variants'));
        const panel = classic.locator('[data-panel-content-type="variants"]').first();
        await panel.waitFor({ timeout: 30_000 });
        await panel.locator('[data-analysis-tab="svs"]').click();
        await classic.getByTestId('variants-sv').first().waitFor({ timeout: 60_000 });
        await settle(classic);
        await shoot(classic, 'variants/classic.png');
        // Back to the new layout for this origin.
        await classic.goto(`${base}/?variants_classic=0`);
        await classic.context().close();
      });
    } finally {
      await stop(server);
    }
  }

  // ── A 3.2.0 session with Variants and the Insertion lens open, migrated (the insertion fixture) ──────────────────
  await shot('session-migrated', async () => {
    const server = serve([]);
    try {
      await ready();
      const bam = path.join(insDir, 'insertion.bam');
      const session = JSON.parse(readFileSync(path.join(repo, 'tests', 'fixtures', 'sessions', '320-variants-lens-graph.json'), 'utf8')
        .replaceAll('/data/sample.bam', bam));
      const file = path.join(work, 'session-320.json');
      writeFileSync(file, JSON.stringify(session));
      const page = await newPage(browser, base);
      await page.getByTestId('load-file-button').waitFor({ timeout: 60_000 });
      await page.unroute('**/api/pick_file**');
      await page.route('**/api/pick_file**', route => route.fulfill({ json: { success: true, path: file, paths: [file] } }));
      await Promise.all([
        page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/import' && r.request().method() === 'POST'),
        page.getByTestId('load-file-button').click(),
      ]);
      await page.locator('[data-panel-content-type="variants"]').first().waitFor({ timeout: 60_000 });
      await settle(page, 2500);
      // The panel's top: one Variants panel at Genotype, the merged tabs dotted (the fixture's variants are not in
      // this BAM, so the table below is empty).
      const box = await page.locator('[data-panel-content-type="variants"]').first().boundingBox();
      const tabs = await page.getByTestId('variants-genotype-chips').boundingBox();
      await shoot(page, 'variants/session-migrated.png', { x: box.x, y: Math.max(0, box.y - 40), width: box.width,
        height: Math.min(900 - Math.max(0, box.y - 40), tabs.y + 130 - Math.max(0, box.y - 40)) });
      await page.context().close();
    } finally {
      await stop(server);
    }
  });

  // ── The graph: an aligned + lifted pair with a graph package ─────────────────────────────────────────────────────
  if (GRAPH_SHOTS.some(wanted)) {
    if (!GRAPH) console.log('graph shots skipped: pass --graph-helper, --graph-package, --lift-bam, --lift-map, --native-bam and --fasta');
    else {
      const server = serve(['--fasta', opts.fasta], { FIBERBROWSER_GRAPH_HELPER: opts.graphHelper, FIBERBROWSER_GRAPH_PACKAGES: opts.graphPackage,
        FIBERBROWSER_GRAPH_REGISTRY: path.join(work, 'graph_registry.json') });
      try {
        await ready();
        const nat = await post('/api/datasets/add', { path: opts.nativeBam, label: 'Sample A · aligned' });
        if (!nat.success) throw new Error('could not add the aligned BAM');
        const page = await newPage(browser, `${base}/?chr=chr3&start=128650000&end=128660000`);
        await page.waitForFunction(() => window.__FIBERBROWSER_STORE__.getState().chroms.length > 0, null, { timeout: 120_000 });
        await page.getByTestId('open-menu-button').click();
        await page.getByTestId('open-menu-add-live-lift').click();
        await page.getByTestId('live-lift-bams').fill(opts.liftBam);
        await page.getByTestId('live-lift-manifest').fill(opts.liftMap);
        await page.getByTestId('live-lift-haplotypes').filter({ hasText: 'MAT' }).waitFor({ timeout: 60_000 });
        // Its name on the server too (the graph card's chart labels are drawn from it, not from the page's text).
        await page.getByTestId('live-lift-dialog').getByLabel('Name (optional)').fill('Sample A · lifted');
        await page.getByTestId('live-lift-add').click();
        await page.waitForFunction(() => window.__FIBERBROWSER_STORE__.getState().panels.some(p => p.viewMode === 'graph'), null, { timeout: 180_000 });
        await page.waitForFunction(() => window.__FIBERBROWSER_STORE__.getState().datasets.some(d => d.live_lift?.key), null, { timeout: 120_000 });
        await page.evaluate(() => { const st = window.__FIBERBROWSER_STORE__;
          st.setState({ datasets: st.getState().datasets.map(d => (d.live_lift ? { ...d, label: 'Sample A · lifted' } : d)) }); });
        const hostId = await store(page, s => s.panels.find(p => p.viewMode === 'graph').id);
        const reg = (await (await fetch(`${base}/api/graph/registrations`)).json()).registrations[0];
        const feats = (await post('/api/graph/features', { registration_id: reg.id, revisions: reg.revisions, target: 'grch38_chr3',
          start: 128_630_000, end: 128_680_000, min_bp: 300 })).features;
        const het = feats.find(f => f.zygosity === 'heterozygous');
        await page.evaluate(([a, b]) => window.__FIBERBROWSER_STORE__.getState().setViewport('chr3', a, b), [het.position - 1500, het.position + 1500]);
        await page.waitForFunction(id => Number(document.querySelector(`[data-testid="graph-host-body"][data-panel-id="${id}"] [data-testid="graph-panel"]`)
          ?.getAttribute('data-graph-reads') || 0) > 20, hostId, { timeout: 180_000 });
        await settle(page, 2000);

        const row = page.locator('[data-find-row]').filter({ has: page.locator('[data-testid="variants-find-seen"][data-seen="graph"]') })
          .filter({ has: page.locator('[data-testid="variants-find-seen"][data-seen="sv"]') }).first();
        await shot('find-aligned-lifted', async () => {
          await variantsAt(page, 'find', { kind: 'insertions' });
          await row.waitFor({ timeout: 300_000 });
          await settle(page, 1500);
          await shoot(page, 'variants/find-aligned-lifted.png');
        });
        await shot('inspect-reads-graph', async () => {
          await variantsAt(page, 'find', { kind: 'insertions' });
          await row.locator('[data-testid="variants-sv-name"], [data-testid="variants-find-name"]').first().click();
          await page.getByTestId('variants-inspect-view-reads+graph').click();
          await page.getByTestId('variants-inspect-reads-graph').locator('[data-testid="variants-graph-path"][data-status="carried"]').first().waitFor({ timeout: 180_000 });
          await page.getByTestId('insertion-lens-carriers').waitFor({ timeout: 180_000 });
          await settle(page, 2000);
          await shoot(page, 'variants/inspect-reads-graph.png');
        });
        await shot('inspect-graph', async () => {
          await page.getByTestId('variants-inspect-view-graph').click();
          await page.locator('[data-testid="variants-graph-path"][data-status="carried"]').first().waitFor({ timeout: 180_000 });
          await settle(page, 1500);
          await shoot(page, 'variants/inspect-graph.png');
        });
        await shot('compare-graph', async () => {
          const hit = await page.evaluate(([pid, p]) => {
            const e = window.__FIBERBROWSER_GRAPH_SCENES__?.[pid];
            const h = e?.scene?.hits.filter(x => (x.payload.kind === 'slot' || x.payload.kind === 'allele')
              && [p, p - 1].includes(x.payload.group?.target?.start) && x.x1 - x.x0 > 2).at(-1);
            return h ? { x: (h.x0 + h.x1) / 2 + e.offset, y: (h.y0 + h.y1) / 2 } : null;
          }, [hostId, het.position]);
          if (!hit) throw new Error('the insertion is not drawn');
          const canvas = page.locator(`[data-testid="graph-host-body"][data-panel-id="${hostId}"] [data-testid="graph-panel-canvas"]`);
          const box = await canvas.boundingBox();
          const css = await canvas.evaluate(c => c.clientWidth);
          await page.mouse.click(box.x + hit.x * (box.width / css), box.y + hit.y * (box.width / css), { button: 'right' });
          await page.getByTestId('graph-panel-menu').getByText(/^Quantify this insertion/).click();
          await page.locator('[data-testid="graph-quant-card"][data-state="ready"]').waitFor({ timeout: 300_000 });
          await settle(page, 2000);
          await shoot(page, 'variants/compare-graph.png');
        });
        await page.context().close();
      } finally {
        await stop(server);
      }
    }
  }
} finally {
  await browser.close();
}

if (opts.compress && written.length) {
  const py = `
import sys
from PIL import Image
w = int(sys.argv[1])
for p in sys.argv[2:]:
    im = Image.open(p).convert('RGB')
    if im.width > w:
        im = im.resize((w, round(im.height * w / im.width)), Image.LANCZOS)
    im = im.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    im.save(p, optimize=True)
`;
  const r = spawnSync(opts.python, ['-c', py, '1600', ...written], { stdio: 'inherit' });
  if (r.status !== 0) console.log('compression failed (Pillow?)');
}
console.log(`${written.length} screenshots${failed ? `, ${failed} FAILED` : ''}`);
process.exit(failed ? 1 : 0);
