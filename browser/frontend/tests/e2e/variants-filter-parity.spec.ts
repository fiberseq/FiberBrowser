// Variants filter parity (3.2.1):
// End-to-end verification against a real FiberBrowser backend and browser UI that:
// 1. A wildcard `*` quality filter (`*/nq >= 200`) and per-layer filter (`*/tq >= 240`, `tf/tq >= 240`)
//    filter Variants > Find, Genotype (HP) and Compare (`layer:tf`) identically to `/api/reads/compact`.
// 2. When a SECOND browser window changes the workspace quality filter on the same server, Window A
//    adopts the change via 3.1.5 `read_settings_revision` and re-asks Variants automatically so its
//    counts update to match the displayed reads without manual reload.
import { test, expect } from './fixtures/server';
import type { Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { openVariantsAt } from './fixtures/panelActions';

const PYTHON = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python';
const CHROM = 'chrV';
const NARROW_VIEW = { chrom: CHROM, start: 9_900, end: 10_250 };
const WIDE_VIEW = { chrom: CHROM, start: 9_500, end: 10_600 };

const MAKE_BAM_SCRIPT = `
import sys
from array import array
import pysam

out_path = sys.argv[1]
chrom, clen = "chrV", 20000
ins_pos, ins_len, snp_pos = 10000, 400, 10200
bases = "ACGT"
ref = [bases[(i * 7 + (i // 13) * 3 + (i // 97)) % 4] for i in range(clen)]
ref[snp_pos] = "A"
ref = "".join(ref)
ins_seq = "".join("CGTA"[(i * 5 + 1) % 4] for i in range(ins_len))
header = {
    "HD": {"VN": "1.6", "SO": "coordinate"},
    "SQ": [{"SN": chrom, "LN": clen}],
    "PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2", "CL": "fiberhmm-call --ma-coord=molecular"}],
}
records = []

def add_read(name, carrier, reverse, low_nq, low_tq):
    r_start = 8000
    if carrier:
        left = ref[r_start:ins_pos]
        mid = list(ref[ins_pos:14000])
        mid[snp_pos - ins_pos] = "G"
        seq = left + ins_seq + "".join(mid)
        cigar = [(0, ins_pos - r_start), (1, ins_len), (0, 14000 - ins_pos)]
    else:
        seq = ref[r_start:14000]
        cigar = [(0, 14000 - r_start)]
    qlen = len(seq)
    shift = ins_len if carrier else 0
    if low_nq:
        fps = [(20, 150, 150), (400, 150, 150), (800, 150, 150), (1850, 450 + shift, 150), (3000 + shift, 150, 150), (qlen - 170, 150, 150)]
    else:
        fps = [(20, 150, 240), (400, 150, 240), (1860, 150, 240), (2080 + shift, 150, 240), (3000 + shift, 150, 240), (qlen - 170, 150, 240)]
    tf_q0 = (10080 - r_start) + shift
    tf_len = 40
    tf_q = 150 if low_tq else 245
    if reverse:
        tf_mol = qlen - (tf_q0 + tf_len) + 1
        nuc_parts = [f"{qlen - (s + l) + 1}-{l}" for s, l, _ in reversed(fps)]
        nuc_aqs = [v for _, _, q in reversed(fps) for v in (q, q, q)]
    else:
        tf_mol = tf_q0 + 1
        nuc_parts = [f"{s + 1}-{l}" for s, l, _ in fps]
        nuc_aqs = [v for _, _, q in fps for v in (q, q, q)]
    a = pysam.AlignedSegment()
    a.query_name = name
    a.query_sequence = seq
    a.flag = 16 if reverse else 0
    a.reference_id = 0
    a.reference_start = r_start
    a.mapping_quality = 60
    a.cigartuples = cigar
    a.query_qualities = pysam.qualitystring_to_array("I" * qlen)
    a.set_tag("ns", array("i", [s for s, _, _ in fps]))
    a.set_tag("nl", array("i", [l for _, l, _ in fps]))
    a.set_tag("nq", array("B", [q for _, _, q in fps]))
    a.set_tag("MA", f"{qlen};nuc+QQQ:{','.join(nuc_parts)};tf+QQQ:{tf_mol}-{tf_len}", "Z")
    a.set_tag("AQ", array("B", nuc_aqs + [tf_q, tf_q, tf_q]))
    a.set_tag("HP", 1 if carrier else 2)
    records.append(a)

for i in range(6):
    add_read(f"car_hi_{i}", True, i % 2 == 1, False, False)
    add_read(f"ref_hi_{i}", False, i % 2 == 1, False, False)
for i in range(4):
    add_read(f"car_ltq_{i}", True, i % 2 == 1, False, True)
    add_read(f"ref_ltq_{i}", False, i % 2 == 1, False, True)
    add_read(f"car_lnq_{i}", True, i % 2 == 1, True, True)
    add_read(f"ref_lnq_{i}", False, i % 2 == 1, True, True)

records.sort(key=lambda r: (r.reference_start, r.query_name))
with pysam.AlignmentFile(out_path, "wb", header=header) as dst:
    for r in records:
        dst.write(r)
pysam.index(out_path)
`;

test.use({
  fixtureBam: async ({}, use) => {
    const dir = mkdtempSync(path.join(tmpdir(), 'fiberbrowser-varfilt-e2e-'));
    const bam = path.join(dir, 'varfilt_parity.bam');
    execFileSync(PYTHON, ['-c', MAKE_BAM_SCRIPT, bam], { stdio: 'inherit' });
    await use(bam);
  },
});

const setQualityFilters = (page: Page, filters: Array<{ layer: string; qualityName: string; minValue: number; enabled: boolean }>) =>
  page.evaluate(f => (window as any).__FIBERBROWSER_STORE__.getState().setQualityFilters(f), filters);

const serverFilters = (page: Page) => page.evaluate(async () => {
  const body = await (await fetch('/api/quality_filters')).json();
  return (body.filters ?? []).map((f: any) => ({ layer: f.layer, quality_name: f.quality_name, min_value: f.min_value }));
});

const displayedCount = (page: Page, view: typeof NARROW_VIEW) => page.evaluate(async (v) => {
  const ds = (await (await fetch('/api/datasets')).json()).datasets[0].id;
  const body = await (await fetch(`/api/reads/compact?chrom=${v.chrom}&start=${v.start}&end=${v.end}&dataset_id=${encodeURIComponent(ds)}&include_layers=true&layer_names=nuc,tf,msp&min_footprints=5&max_reads=0`)).json();
  return (body.reads ?? []).length as number;
}, view);

async function openBrowser(page: Page, url: string) {
  await page.goto(url);
  await page.waitForLoadState('networkidle');
  await expect(page.locator('canvas[data-copilot-track="reads"]').first()).toBeVisible({ timeout: 60_000 });
  await expect.poll(() => page.locator('[data-read-track-loading="true"]').count(), { timeout: 60_000 }).toBe(0);
}

test('Variants Find, Genotype and Compare match displayed reads under wildcard quality filters and cross-window changes', async ({ server, page }) => {
  test.setTimeout(240_000);
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));

  await page.context().addInitScript(() => {
    (window as any).__FIBERBROWSER_E2E_EXPOSE_STORE = true;
    (window as any).__FIBERBROWSER_E2E_DISABLE_GENOME_AUTOLOAD = true;
    localStorage.removeItem('fiberbrowser_variants_classic');
    sessionStorage.setItem('fiberhmm_welcome_dismissed', '1');
  });

  await page.setViewportSize({ width: 1440, height: 900 });
  await openBrowser(page, `${server.baseUrl}/?chr=${NARROW_VIEW.chrom}&start=${NARROW_VIEW.start}&end=${NARROW_VIEW.end}`);

  // Start with no quality filters so all 28 reads (14 carriers + 14 non-carriers) are displayed.
  await setQualityFilters(page, []);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([]);
  expect(await displayedCount(page, NARROW_VIEW)).toBe(28);

  // Open Variants > Find: insertion cell reports n=28 before filtering.
  await openVariantsAt(page, { tab: 'find' });
  const insRow = page.locator('[data-testid="variants-sv"][data-sv^="I:"]');
  await expect(insRow).toHaveCount(1, { timeout: 60_000 });
  const cell = insRow.getByTestId('variants-find-cell').first();
  await expect(cell).toHaveAttribute('data-n', '28', { timeout: 30_000 });

  // Open a SECOND window on the same server and apply */nq >= 200 from Window B!
  // Window A must adopt the workspace filter via 3.1.5 read_settings_revision and re-ask Variants automatically.
  const second = await page.context().newPage();
  await openBrowser(second, `${server.baseUrl}/?chr=${NARROW_VIEW.chrom}&start=${NARROW_VIEW.start}&end=${NARROW_VIEW.end}`);
  await setQualityFilters(second, [{ layer: '*', qualityName: 'nq', minValue: 200, enabled: true }]);
  await expect.poll(() => serverFilters(second), { timeout: 30_000 }).toEqual([
    { layer: '*', quality_name: 'nq', min_value: 200 },
  ]);

  // Focus Window A so checkServerReadSettings runs promptly and Find updates to n=20 (matching display!).
  await page.bringToFront();
  expect(await displayedCount(page, NARROW_VIEW)).toBe(20);
  await expect(cell).toHaveAttribute('data-n', '20', { timeout: 30_000 });

  // Check Genotype > HP tag: exact per-row HP1=10 and HP2=10 counts (sum=20), matching the 20 displayed reads.
  await openVariantsAt(page, { tab: 'genotype' });
  await page.getByTestId('variants-source-hp').click();
  const genoTable = page.getByTestId('variants-genotype-table');
  await expect(genoTable).toBeVisible({ timeout: 30_000 });
  const hpCounts = await genoTable.evaluate(el => {
    const rows: Record<string, string> = {};
    for (const tr of Array.from(el.querySelectorAll('tbody tr'))) {
      const cells = Array.from(tr.querySelectorAll('td,th')).map(c => (c.textContent ?? '').trim());
      // Column 0 is the row checkbox; column 1 is the group label ("HP 1", "HP 2"); column 2 is the read count.
      if (cells.length >= 3) rows[cells[1]] = cells[2];
    }
    return rows;
  });
  expect(Object.keys(hpCounts).sort()).toEqual(['HP 1', 'HP 2']);
  const hpValues = Object.values(hpCounts).map(v => parseInt(v, 10)).filter(n => Number.isFinite(n));
  expect(hpValues.reduce((a, b) => a + b, 0)).toBe(20);
  expect(hpValues.sort((a, b) => a - b)).toEqual([10, 10]);

  // Verify the ACTUAL Compare UI card under */nq >= 200 on the narrow view (Spanning OFF!):
  // the card itself must send the displayed viewport `views` and return exactly the 20 displayed reads.
  await openVariantsAt(page, { tab: 'find' });
  await expect(insRow).toHaveCount(1, { timeout: 60_000 });
  const nqCompareRespPromise = page.waitForResponse(
    r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST' && r.ok(),
    { timeout: 60_000 },
  );
  await insRow.getByTestId('variants-find-row-menu').click();
  await page.getByTestId('variants-find-compare').click();
  const card = page.getByTestId('variant-quant-card');
  const nqCompareResp = await nqCompareRespPromise;
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 60_000 });
  const nqReqBody = nqCompareResp.request().postDataJSON();
  const nqResBody = await nqCompareResp.json();
  const dsId = Object.keys(nqResBody.read_names ?? {})[0];
  expect(nqReqBody.views?.[dsId]).toEqual([NARROW_VIEW.start, NARROW_VIEW.end]);
  const nqUiReadIds = new Set(Object.values(nqResBody.read_names?.[dsId] ?? {}) as string[]);
  const nqDispReadIds = new Set(await page.evaluate(async (v) => {
    const ds = (await (await fetch('/api/datasets')).json()).datasets[0].id;
    const body = await (await fetch(`/api/reads/compact?chrom=${v.chrom}&start=${v.start}&end=${v.end}&dataset_id=${encodeURIComponent(ds)}&include_layers=true&layer_names=nuc,tf,msp&min_footprints=5&max_reads=0`)).json();
    return (body.reads ?? []).map((r: any) => String(r.id));
  }, NARROW_VIEW));
  expect(nqUiReadIds.size).toBe(20);
  expect(nqUiReadIds).toEqual(nqDispReadIds);

  // Switch to wider view while */nq >= 200 is still active: Compare must automatically re-ask with
  // WIDE_VIEW and return all 28 surviving reads (0 not_covering!).
  const wideNqRespPromise = page.waitForResponse(
    r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST' && r.ok(),
    { timeout: 60_000 },
  );
  await page.evaluate((v) => (window as any).__FIBERBROWSER_STORE__.getState().setViewport(v.chrom, v.start, v.end), WIDE_VIEW);
  const wideNqResp = await wideNqRespPromise;
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 30_000 });
  const wideNqBody = await wideNqResp.json();
  expect(Object.keys(wideNqBody.read_names?.[dsId] ?? {}).length).toBe(28);
  expect(wideNqBody.counts?.['not covering'] ?? 0).toBe(0);

  // Enable `layer:tf` on the `junction` bound (where the synthetic 40 bp TF sits at 10080-10120 for all reads),
  // then switch from */nq >= 200 to */tq >= 240 on WIDE_VIEW: the live Compare card must automatically
  // re-ask /api/variants/quantify and its returned layer:tf units must match /api/reads/compact.
  const partRespPromise = page.waitForResponse(
    r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST' && r.ok(),
    { timeout: 60_000 },
  );
  await page.getByTestId('variant-quant-part').selectOption('junction');
  await partRespPromise;
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 30_000 });

  const tfEnableRespPromise = page.waitForResponse(
    r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST' && r.ok(),
    { timeout: 60_000 },
  );
  await page.getByTestId('variant-quant-measure-layer:tf').click();
  await tfEnableRespPromise;
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 30_000 });

  const tqCompareRespPromise = page.waitForResponse(
    r => r.url().includes('/api/variants/quantify') && r.request().method() === 'POST' && r.ok(),
    { timeout: 60_000 },
  );
  await setQualityFilters(page, [{ layer: '*', qualityName: 'tq', minValue: 240, enabled: true }]);
  await expect.poll(() => serverFilters(page), { timeout: 30_000 }).toEqual([
    { layer: '*', quality_name: 'tq', min_value: 240 },
  ]);
  const tqCompareResp = await tqCompareRespPromise;
  await expect(card).toHaveAttribute('data-state', 'ready', { timeout: 30_000 });
  const tqResBody = await tqCompareResp.json();
  const tqDispTf = await page.evaluate(async (v) => {
    const ds = (await (await fetch('/api/datasets')).json()).datasets[0].id;
    const disp = await (await fetch(`/api/reads/compact?chrom=${v.chrom}&start=${v.start}&end=${v.end}&dataset_id=${encodeURIComponent(ds)}&include_layers=true&layer_names=nuc,tf,msp&min_footprints=5&max_reads=0`)).json();
    const out: Record<string, number> = {};
    for (const r of disp.reads ?? []) {
      const ivs = r.layers?.tf?.intervals ?? [];
      out[r.id] = ivs.reduce((s: number, iv: number[]) => s + Math.max(0, iv[1] - iv[0]), 0);
    }
    return out;
  }, WIDE_VIEW);
  const tqNames = tqResBody.read_names?.[dsId] ?? {};
  const tqUnits = tqResBody.data?.['layer:tf']?.units ?? {};
  expect(Object.keys(tqUnits).length).toBe(28);
  const mismatches: string[] = [];
  for (const [uid, pair] of Object.entries(tqUnits) as Array<[string, number[]]>) {
    const rname = tqNames[uid.split('\x01')[1]];
    // Every low-TQ read must report 0 TF bp in the actual Compare card response, matching display!
    if (tqDispTf[rname] === 0 && pair[0] !== 0) mismatches.push(`${rname}: quant=${pair[0]} disp=0`);
    if (tqDispTf[rname] > 0 && pair[0] !== tqDispTf[rname]) mismatches.push(`${rname}: quant=${pair[0]} disp=${tqDispTf[rname]}`);
  }
  expect(mismatches).toEqual([]);

  await second.close();
  expect(errors).toEqual([]);
});
