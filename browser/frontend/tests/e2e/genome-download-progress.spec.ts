/**
 * A registry genome's annotation download shows its progress and can be cancelled (owner, 3.1.2 preview: "Reset to
 * hg38 genes" sat on a spinner for over 10 minutes on a slow link, with no bytes, total, rate or cancel).
 *
 * All data is synthetic and local: a scratch HOME whose genome cache holds a small synthetic sacCer3 FASTA, a yeast
 * BAM, and a local HTTP server that serves a small gzipped GTF slowly. FIBERBROWSER_GENOME_URLS points the catalog's
 * sacCer3 annotation at it; every other download goes to a dead proxy. The first download is cancelled midway (the
 * bar has advanced; no partial file stays; no genes are loaded); the second runs to the end and loads the genes.
 */
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import { test, expect } from './fixtures/nativeDialogs';
import { pickRandomPort, requireTestPorts, startServer, type ServerProcess } from './fixtures/server';
import { PYTHON } from './fixtures/syntheticData';

requireTestPorts(2);

const MAKE_DATA = String.raw`
import os, random, sys
import pysam
out = sys.argv[1]
genomes = os.path.join(out, "home", ".fiberhmm", "genomes")
os.makedirs(genomes, exist_ok=True)
rng = random.Random(11)
YEAST = [("chrI", 230218), ("chrII", 813184), ("chrIII", 316620), ("chrIV", 1531933), ("chrV", 576874),
         ("chrVI", 270161), ("chrVII", 1090940), ("chrVIII", 562643), ("chrIX", 439888), ("chrX", 745751),
         ("chrXI", 666816), ("chrXII", 1078177), ("chrXIII", 924431), ("chrXIV", 784333), ("chrXV", 1091291),
         ("chrXVI", 948066), ("chrM", 85779)]
fa = os.path.join(genomes, "sacCer3.fa")
first = None
with open(fa, "w") as fh:
    for name, n in YEAST:
        s = "".join(rng.choice("ACGT") for _ in range(n)) if name == "chrI" else "N" * n
        if name == "chrI":
            first = s
        fh.write(">%s\n" % name)
        for i in range(0, n, 60):
            fh.write(s[i:i + 60] + "\n")
pysam.faidx(fa)
open(fa + ".source", "w").write("https://hgdownload.soe.ucsc.edu/goldenPath/sacCer3/bigZips/sacCer3.fa.gz")
with open(os.path.join(out, "sacCer3.gtf"), "w") as fh:
    for k in range(1500):
        start = 10000 + (k % 60) * 3000
        end = start + 1500
        attrs = 'gene_id "G%04d"; gene_name "YEAST_gene%d"; gene_biotype "protein_coding";' % (k, k)
        t = attrs + ' transcript_id "T%04d"; transcript_name "YEAST_gene%d-RA";' % (k, k)
        fh.write("chrI\tsynthetic\tgene\t%d\t%d\t.\t+\t.\t%s\n" % (start, end, attrs))
        fh.write("chrI\tsynthetic\ttranscript\t%d\t%d\t.\t+\t.\t%s\n" % (start, end, t))
        fh.write("chrI\tsynthetic\texon\t%d\t%d\t.\t+\t.\t%s\n" % (start, end, t))
header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": n, "LN": l} for n, l in YEAST]}
tmp = os.path.join(out, "yeast.unsorted.bam")
with pysam.AlignmentFile(tmp, "wb", header=header) as bam:
    for i in range(40):
        pos = 10000 + i * 200
        seq = first[pos:pos + 2000].upper()
        a = pysam.AlignedSegment()
        a.query_name = "read%03d" % i
        a.query_sequence = seq
        a.flag = 0
        a.reference_id = 0
        a.reference_start = pos
        a.mapping_quality = 60
        a.cigar = [(0, len(seq))]
        a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
        bam.write(a)
pysam.sort("-o", os.path.join(out, "yeast.bam"), tmp)
os.remove(tmp)
pysam.index(os.path.join(out, "yeast.bam"))
`;

const OFFLINE = {
  HTTPS_PROXY: 'http://127.0.0.1:9', HTTP_PROXY: 'http://127.0.0.1:9', https_proxy: 'http://127.0.0.1:9',
  http_proxy: 'http://127.0.0.1:9', NO_PROXY: '127.0.0.1,localhost', no_proxy: '127.0.0.1,localhost',
};

/** A slow mirror: the body in `chunk`-byte pieces every `delayMs` (Content-Length sent). */
function slowServer(body: Buffer, pace: { chunk: number; delayMs: number }) {
  const sockets = new Set<import('node:net').Socket>();
  const server = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/gzip', 'Content-Length': String(body.length) });
    let at = 0;
    const tick = () => {
      if (res.destroyed) return;
      if (at >= body.length) { res.end(); return; }
      res.write(body.subarray(at, at + pace.chunk));
      at += pace.chunk;
      setTimeout(tick, pace.delayMs);
    };
    tick();
  });
  server.on('connection', s => { sockets.add(s); s.on('close', () => sockets.delete(s)); });
  return {
    server,
    close: () => new Promise<void>(resolve => { for (const s of sockets) s.destroy(); server.close(() => resolve()); }),
  };
}

let proc: ServerProcess | null = null;
let mirror: ReturnType<typeof slowServer> | null = null;
test.afterEach(async () => {
  if (proc && proc.exitCode === null && proc.signalCode === null) proc.kill('SIGTERM');
  proc = null;
  await mirror?.close();
  mirror = null;
});

test('the annotation download shows bytes of its total and a rate, Cancel keeps the genes as they were, and a full download loads them', async ({ page }) => {
  test.setTimeout(240_000);
  const dir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-genome-download-'));
  const run = spawnSync(PYTHON, ['-c', MAKE_DATA, dir], { encoding: 'utf-8' });
  if (run.status !== 0) throw new Error(`synthetic data failed:\n${run.stderr}`);
  const home = path.join(dir, 'home');
  const genomes = path.join(home, '.fiberhmm', 'genomes');

  // Stored (level 0) so the slow body is big enough to watch (under 1 MB).
  const gz = zlib.gzipSync(readFileSync(path.join(dir, 'sacCer3.gtf')), { level: 0 });
  // About 25 KB/s, the owner's slow link.
  const pace = { chunk: 2048, delayMs: 80 };
  mirror = slowServer(gz, pace);
  const mirrorPort = await pickRandomPort();
  await new Promise<void>(resolve => mirror!.server.listen(mirrorPort, '127.0.0.1', () => resolve()));
  const urls = path.join(dir, 'genome_urls.json');
  writeFileSync(urls, JSON.stringify({ sacCer3: { gtf_url: `http://127.0.0.1:${mirrorPort}/sacCer3.gtf.gz` } }));

  proc = await startServer(null, await pickRandomPort(), {
    runtimeFile: path.join(home, '.fiberhmm', 'browser_runtime.json'), noTestFasta: true,
    extraArgs: ['--dataset', path.join(dir, 'yeast.bam'), '--fasta', path.join(genomes, 'sacCer3.fa')],
    env: { HOME: home, FIBERBROWSER_GENOME_URLS: urls, ...OFFLINE },
  });
  const base = proc.baseUrl;
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(() => { try { localStorage.clear(); } catch { /* fresh */ } });
  await page.setViewportSize({ width: 1400, height: 900 });
  await page.goto(`${base}/?locus=chrI:9000-30000`);
  await page.waitForLoadState('networkidle');

  const inTrack = page.getByTestId('genes-prompt');
  const notice = page.getByTestId('genes-notice-prompt');
  await expect(inTrack.or(notice).first()).toBeVisible({ timeout: 60_000 });
  const prompt = (await inTrack.count()) ? inTrack.first() : notice.first();
  const id = (await inTrack.count()) ? 'genes-prompt' : 'genes-notice-prompt';
  await expect(prompt.getByTestId(`${id}-button`)).toHaveText('Load sacCer3 genes');

  // 1. The download: a card with the stage, a determinate bar that advances, bytes of the total and a rate.
  await prompt.getByTestId(`${id}-button`).click();
  const card = page.getByTestId('genome-download-card');
  await expect(card).toBeVisible({ timeout: 30_000 });
  await expect(card).toHaveAttribute('data-genome', 'sacCer3');
  await expect(card.getByText(/^Downloading sacCer3 genes from 127\.0\.0\.1:\d+$/)).toBeVisible({ timeout: 30_000 });
  const bar = card.locator('[role="progressbar"]');
  const percent = async () => Number(await bar.getAttribute('aria-valuenow') ?? '-1');
  await expect.poll(percent, { timeout: 30_000 }).toBeGreaterThan(0);
  const first = await percent();
  await expect.poll(percent, { timeout: 30_000 }).toBeGreaterThan(first);
  await expect(card.getByTestId('genome-download-bar-text')).toHaveText(/^[\d.]+ \/ [\d.]+ (KB|MB) completed$/);
  await expect(card.getByTestId('genome-download-message')).toHaveText(/^[\d.]+ KB\/s$/);
  await expect.poll(percent, { timeout: 30_000 }).toBeGreaterThanOrEqual(25);
  const shots = process.env.FIBERBROWSER_E2E_SHOTS_DIR;
  if (shots) {
    await page.screenshot({ path: path.join(shots, 'genome-download-progress.png') });
    await card.screenshot({ path: path.join(shots, 'genome-download-card.png') });
  }

  // 2. Cancel (before the end): the request answers cancelled, no partial file stays, and no genes are loaded.
  expect(await percent()).toBeLessThan(100);
  await card.getByTestId('genome-download-cancel').click();
  await expect(card).toHaveCount(0, { timeout: 30_000 });
  await expect(prompt.getByTestId(`${id}-error`)).toHaveText('Cancelled. The loaded annotation was not changed.');
  if (shots) await page.screenshot({ path: path.join(shots, 'genome-download-cancelled.png') });
  expect((await (await fetch(`${base}/api/status`)).json()).gene_count ?? 0).toBe(0);
  expect(readdirSync(genomes).filter(n => n.startsWith('sacCer3.gtf'))).toEqual([]);

  // 3. Again, faster: it runs to the end and the genes load.
  pace.chunk = 65536;
  pace.delayMs = 40;
  await prompt.getByTestId(`${id}-retry`).click();
  await expect.poll(async () => (await (await fetch(`${base}/api/status`)).json()).gene_count, { timeout: 60_000 }).toBe(1500);
  await expect(page.getByTestId('genome-download-card')).toHaveCount(0, { timeout: 30_000 });
  expect(readdirSync(genomes).filter(n => n.startsWith('sacCer3.gtf'))).toEqual(['sacCer3.gtf']);
  expect(errors).toEqual([]);
});
