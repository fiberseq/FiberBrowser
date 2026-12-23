/**
 * Screenshots for the Feature hub workspace page (docs/workflows/hub-workspace.md): the rail groups, Tutorial in the
 * More menu, the class menu and the selection bar, and the full-window hub (Overview, the Find tabs: Footprint
 * classes, NFR families, Nucleosomes, State rules; All feature sets, Combinations, Associate, Differential, Quantify, Overlay, the tray) and
 * the docked strip. Runs against a server you started on the bundled NAPA demo, with --no-token and a scratch HOME:
 *
 *   python browser.py -b browser/data/demo/napa_ddda.bam -f hg38.fa -p PORT --no-token --no-open --copilot off
 *   node scripts/capture-hub-screenshots.mjs --base-url http://127.0.0.1:PORT [--out ../../docs/images] [--only a,b]
 *
 * The FASTA must have chr19 (a local hg38; nothing is downloaded). The server needs FiberHMM with the consensus
 * module: the selection shots run Find classes on the demo (several minutes on a busy machine) and right-click two
 * classes on the class track, as a reader would; the Nucleosomes shot runs the nucleosome analysis (FiberHMM's nuc
 * module), and State rules runs on two neutral genes added to the view. The hub workspace is on by default (3.2).
 * NFR families needs the analysis features pack. No native file dialog opens: /api/pick_file is answered "cancelled".
 *
 * Each shot is optional: a failure is logged as FAILED and the next one runs; the exit status is 1 if any failed.
 * --raw DIR also keeps the uncompressed 1440x900 (DPR 2) pictures there. PNGs are compressed to 1600 px and 256
 * colours (Pillow; --python, --no-compress).
 */
import { chromium } from '@playwright/test';
import { copyFileSync, mkdirSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const opts = { baseUrl: null, out: path.resolve(here, '../../../docs/images'), only: null, raw: null, python: process.env.FIBERBROWSER_TEST_PYTHON || 'python3', compress: true };
for (let i = 2; i < process.argv.length; i++) {
  const a = process.argv[i];
  const next = () => process.argv[++i];
  if (a === '--base-url') opts.baseUrl = next().replace(/\/$/, '');
  else if (a === '--out') opts.out = path.resolve(next());
  else if (a === '--only') opts.only = new Set(next().split(','));
  else if (a === '--raw') opts.raw = path.resolve(next());
  else if (a === '--python') opts.python = next();
  else if (a === '--no-compress') opts.compress = false;
  else throw new Error(`Unknown option ${a}`);
}
if (!opts.baseUrl) throw new Error('--base-url is required');

const VIEW = { chrom: 'chr19', start: 47_514_500, end: 47_518_985 };
const SELECTION_SHOTS = ['class-menu', 'selection-bar', 'hub-overview', 'find-footprints', 'find-nfrs', 'find-nucleosomes', 'state-rules', 'hub-sets',
  'hub-combinations', 'hub-associate', 'hub-differential', 'hub-quantify', 'hub-overlay', 'hub-tray', 'hub-docked'];
// Two neutral genes (one per strand) for State rules' TSS and TES anchors (not real annotation).
const GENES = [
  { id: 'GENEP', name: 'GENEP', chrom: 'chr19', start: 47_515_400, end: 47_517_400, strand: '+', biotype: 'protein_coding', exons: [] },
  { id: 'GENEM', name: 'GENEM', chrom: 'chr19', start: 47_515_000, end: 47_517_900, strand: '-', biotype: 'protein_coding', exons: [] },
];
const wanted = name => !opts.only || opts.only.has(name);

const sleep = ms => new Promise(r => setTimeout(r, ms));
const store = (page, fn) => page.evaluate(f => new Function('s', `return (${f})(s)`)(window.__FIBERBROWSER_STORE__.getState()), fn.toString());
const written = [];
let failed = 0;

async function newPage(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 });
  const page = await ctx.newPage();
  await page.route('**/api/pick_file**', route => route.fulfill({ status: 200, contentType: 'application/json', body: '{"cancelled":true}' }));
  await page.addInitScript(() => {
    window.__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    window.__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    try {
      localStorage.clear(); sessionStorage.clear();
      sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
      // The NFR families tab (analysis features pack, a Preview panel) is offered with previews on.
      localStorage.setItem('fiberbrowser_show_preview_features', 'true');
    } catch { /* private mode */ }
  });
  await page.goto(opts.baseUrl);
  await page.waitForLoadState('networkidle');
  for (let i = 0; i < 60 && !(await store(page, s => s.datasets.length)); i++) await sleep(500);
  await page.getByTestId('panel-rail-coach-dismiss').click({ timeout: 3000 }).catch(() => {});
  await page.evaluate(v => window.__FIBERBROWSER_STORE__.getState().setViewport(v.chrom, v.start, v.end), VIEW);
  return page;
}

async function settle(page, ms = 1200) {
  await page.waitForLoadState('networkidle', { timeout: 20_000 }).catch(() => {});
  for (const text of ['Updating…', 'Reading the feature sets…', 'Scanning peaks…']) {
    await page.getByText(text).first().waitFor({ state: 'hidden', timeout: 90_000 }).catch(() => {});
  }
  await sleep(ms);
}

async function shoot(page, rel) {
  const file = path.join(opts.out, rel);
  mkdirSync(path.dirname(file), { recursive: true });
  await page.screenshot({ path: file, animations: 'disabled' });
  if (opts.raw) { mkdirSync(opts.raw, { recursive: true }); copyFileSync(file, path.join(opts.raw, path.basename(file))); }
  written.push(file);
  console.log(`  wrote ${rel}`);
}

async function shot(name, fn) {
  if (!wanted(name)) return;
  console.log(`shot ${name}`);
  try { await fn(); } catch (e) { failed++; console.log(`  FAILED ${name}: ${String(e.message).split('\n')[0]}`); }
}

async function closeSidePanels(page) {
  await page.evaluate(() => {
    const s = window.__FIBERBROWSER_STORE__.getState();
    for (const p of s.panels.filter(x => x.contentType !== 'dataset')) s.closeAnalysisPanel?.(p.id);
  });
}

/** Find classes on the view (the Footprints panel's run), then wait for the class track. */
async function findClasses(page) {
  await page.evaluate(() => window.__FIBERBROWSER_STORE__.getState().openAnalysisPanel('footprint-analysis'));
  await page.getByTestId('consensus-tools').getByTestId('run-lattice-consensus').click({ timeout: 30_000 });
  for (let i = 0; i < 600; i++) {
    const done = await page.evaluate(() => fetch('/api/footprint/consensus/jobs').then(r => r.json()).then(j => (j.jobs || []).some(x => x.status === 'complete')).catch(() => false));
    if (done) break;
    await sleep(3000);
  }
  const families = page.locator('[data-testid^="consensus-family-track-"] g[data-family-id]');
  await families.first().waitFor({ timeout: 120_000 });
  return families;
}

async function openHub(page, nav) {
  if (!(await page.getByTestId('hub-workspace').count())) await page.keyboard.press('h');
  const hub = page.getByTestId('hub-workspace');
  await hub.waitFor({ timeout: 15_000 });
  if (nav) {
    await hub.getByTestId(`hub-nav-${nav}`).click();
    await hub.getByTestId(`hub-tab-${nav}`).waitFor({ timeout: 30_000 });
  }
  return hub;
}

const browser = await chromium.launch();
try {
  const page = await newPage(browser);
  await settle(page, 2000);

  await shot('rail-groups', async () => {
    await closeSidePanels(page);
    await settle(page);
    await shoot(page, 'feature-hub/rail-groups.png');
  });

  await shot('tutorial-menu', async () => {
    await page.getByTestId('toolbar-more-button').click();
    await page.getByTestId('tutorial-menu-button').waitFor();
    await page.getByTestId('tutorial-menu-button').hover();
    await sleep(400);
    await shoot(page, 'feature-hub/tutorial-menu.png');
    await page.keyboard.press('Escape');
  });

  if (SELECTION_SHOTS.some(wanted)) {
    let families = null;
    try {
      console.log('Find classes on the demo view (several minutes)…');
      families = await findClasses(page);
    } catch (e) {
      failed++;
      console.log(`  FAILED find classes: ${String(e.message).split('\n')[0]}`);
    }
    if (families) {
      const n = await families.count();
      const picks = [0, Math.min(n - 1, 2)].filter((x, j, a) => a.indexOf(x) === j);

      await shot('class-menu', async () => {
        await settle(page);
        await families.nth(picks[0]).click({ button: 'right' });
        await page.getByTestId('track-context-menu').or(page.locator('[role="menu"]')).first().waitFor({ timeout: 10_000 });
        await sleep(400);
        await shoot(page, 'feature-hub/class-menu.png');
        await page.keyboard.press('Escape');
      });

      // The selection: two classes, each right-clicked on the class track.
      for (const i of picks) {
        if ((await store(page, s => s.selectedFeatures.length)) >= picks.length) break;
        await families.nth(i).click({ button: 'right' });
        await page.keyboard.press('Escape');
      }

      await shot('selection-bar', async () => {
        await page.getByTestId('feature-selection-chip').waitFor({ timeout: 10_000 });
        await settle(page);
        await shoot(page, 'feature-hub/selection-bar.png');
      });

      await shot('hub-overview', async () => {
        const hub = await openHub(page);
        // The hub reopens on its last tab (the Find classes run showed Footprint classes): go to the Overview.
        await hub.getByTestId('hub-nav-overview').click();
        await hub.getByTestId('hub-overview').waitFor({ timeout: 15_000 });
        await settle(page, 2000);
        await shoot(page, 'feature-hub/workspace-overview.png');
      });

      await shot('find-footprints', async () => {
        const hub = await openHub(page, 'footprints');
        await hub.locator('[data-panel-content-type="footprint-analysis"]').waitFor({ timeout: 30_000 });
        await settle(page, 2000);
        await shoot(page, 'feature-hub/find-footprints.png');
      });

      await shot('find-nfrs', async () => {
        const hub = await openHub(page);
        if (!(await hub.getByTestId('hub-nav-nfrs').count())) throw new Error('no NFR families tab (the analysis features pack is not in this build)');
        await openHub(page, 'nfrs');
        const body = hub.locator('[data-panel-content-type="accessibility"]');
        await body.waitFor({ timeout: 30_000 });
        if (!(await body.getByTestId('nfr-card').count())) await body.getByTestId('nfr-find').click();
        await body.getByTestId('nfr-card').first().waitFor({ timeout: 600_000 });
        await settle(page, 2000);
        await shoot(page, 'feature-hub/find-nfrs.png');
      });

      await shot('find-nucleosomes', async () => {
        const hub = await openHub(page, 'nucleosomes');
        const body = hub.locator('[data-panel-content-type="nucleosomes"]');
        await body.waitFor({ timeout: 30_000 });
        for (let i = 0; i < 600 && (await body.getByTestId('nuc-job').getAttribute('data-state').catch(() => null)) !== 'complete'; i++) await sleep(2000);
        await body.getByTestId('nuc-geo-row').first().waitFor({ timeout: 240_000 });
        await settle(page, 2000);
        await shoot(page, 'feature-hub/find-nucleosomes.png');
      });

      await shot('state-rules', async () => {
        await page.evaluate(genes => window.__FIBERBROWSER_STORE__.getState().setGenes(genes), GENES);
        await sleep(1500);
        if ((await store(page, s => s.genes.length)) !== 2) await page.evaluate(genes => window.__FIBERBROWSER_STORE__.getState().setGenes(genes), GENES);
        const hub = await openHub(page, 'state-rules');
        const tab = hub.getByTestId('hub-tab-state-rules');
        await tab.getByTestId('sr-run').click();
        await tab.getByTestId('sr-result-row').first().waitFor({ timeout: 180_000 });
        await settle(page, 2000);
        await shoot(page, 'feature-hub/state-rules.png');
      });

      await shot('hub-sets', async () => {
        const hub = await openHub(page, 'sets');
        await hub.locator('[data-testid="hub-row"]').first().waitFor({ timeout: 60_000 });
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-sets.png');
      });

      await shot('hub-combinations', async () => {
        const hub = await openHub(page, 'combos');
        await hub.getByTestId('hub-combos-table').waitFor({ timeout: 120_000 }).catch(() => {});
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-combinations.png');
      });

      await shot('hub-associate', async () => {
        await openHub(page, 'assoc');
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-associate.png');
      });

      await shot('hub-differential', async () => {
        // One dataset here: A against B are the two selected classes' reads (read groups).
        const hub = await openHub(page, 'differential');
        await hub.getByTestId('hub-diff-group-classes').click();
        await hub.getByTestId('plots-diff-plot').and(page.locator('[data-state="current"]')).waitFor({ timeout: 180_000 }).catch(() => {});
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-differential.png');
      });

      await shot('hub-quantify', async () => {
        // Quantify by selection: the first class's carriers vs non-carriers, the other class's share.
        const hub = await openHub(page, 'quantify');
        await hub.getByTestId('hub-quant-compare-selection').click();
        await hub.getByTestId('hub-quant-card').and(page.locator('[data-state="ready"]')).waitFor({ timeout: 180_000 }).catch(() => {});
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-quantify.png');
      });

      await shot('hub-overlay', async () => {
        const hub = await openHub(page, 'overlay');
        const tab = hub.getByTestId('overlay-tab');
        await tab.waitFor({ timeout: 30_000 });
        // The accessibility peaks in view as the loci (a set every demo view has).
        await tab.getByTestId('overlay-loci').selectOption('set');
        const setSelect = tab.getByTestId('overlay-set');
        // The peaks set is listed once the hub has read the view's sets.
        for (let i = 0; i < 60 && !(await setSelect.locator('option', { hasText: /Peaks · Accessibility/ }).count()); i++) await sleep(500);
        const value = await setSelect.locator('option').evaluateAll(os => os.find(o => /Peaks · Accessibility/.test(o.textContent || ''))?.value || '');
        if (!value) throw new Error('no accessibility peaks set in view');
        await setSelect.selectOption(value);
        // A layer the demo's reads carry (the nucleosome-segment layers need FiberHMM's nucleosome outputs).
        const layers = await tab.getByTestId('overlay-layer').locator('option').evaluateAll(os => os.map(o => ({ value: o.value, label: o.textContent || '' })));
        console.log(`  overlay layers: ${layers.map(l => l.label).join(', ')}`);
        const order = [...layers.filter(l => l.value.startsWith('layer:') && /^(nuc|msp|acc)/i.test(l.label)), ...layers.filter(l => l.value === 'nucleosome' || l.value === 'tf')];
        let measured = false;
        for (const layer of order) {
          await tab.getByTestId('overlay-layer').selectOption(layer.value);
          await tab.getByTestId('overlay-run').click();
          await tab.getByTestId('overlay-result').waitFor({ timeout: 180_000 });
          await tab.getByTestId('overlay-run').filter({ hasText: /^Overlay$/ }).waitFor({ timeout: 180_000 });
          await settle(page, 800);
          const text = await tab.getByTestId('overlay-result').innerText();
          if (!/ 0 molecules over 0 loci/.test(text)) { measured = true; console.log(`  overlay layer: ${layer.label}`); break; }
        }
        if (!measured) throw new Error('no layer of the demo measured molecules over the loci');
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-overlay.png');
      });

      await shot('hub-tray', async () => {
        const hub = await openHub(page, 'combos');
        const tray = hub.getByTestId('hub-tray');
        await tray.waitFor({ timeout: 15_000 });
        await settle(page, 1000);
        const file = path.join(opts.out, 'feature-hub/tray.png');
        mkdirSync(path.dirname(file), { recursive: true });
        await tray.screenshot({ path: file, animations: 'disabled' });
        if (opts.raw) { mkdirSync(opts.raw, { recursive: true }); await page.screenshot({ path: path.join(opts.raw, 'tray_full.png'), animations: 'disabled' }); copyFileSync(file, path.join(opts.raw, 'tray.png')); }
        written.push(file);
        console.log('  wrote feature-hub/tray.png');
      });

      await shot('hub-docked', async () => {
        if (await page.getByTestId('hub-workspace').count()) await page.keyboard.press('Escape');
        await closeSidePanels(page);
        await page.evaluate(() => window.__FIBERBROWSER_STORE__.getState().openAnalysisPanel('feature-hub'));
        const panel = page.locator('[data-panel-content-type="feature-hub"]');
        await panel.getByTestId('hub-panel').waitFor({ timeout: 15_000 });
        // Compare: its sub-strip, Combinations for the selection, and the Selection card.
        await panel.locator('[data-analysis-tab="compare"]').first().click();
        await panel.getByTestId('hub-strip-compare').waitFor({ timeout: 15_000 });
        await panel.getByTestId('hub-combos-table').waitFor({ timeout: 120_000 }).catch(() => {});
        await panel.getByTestId('hub-docked-compare-card').scrollIntoViewIfNeeded();
        await settle(page, 1500);
        await shoot(page, 'feature-hub/workspace-docked.png');
      });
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
