/**
 * The DddA CpG mask in the New run wizard and the Library re-call: a policy (--cpg-mask-policy) or Off
 * (--no-use-m5c), with the stand-in pipeline (tests/fake_fiberhmm_pipeline.py). With FAKE_PIPELINE_NO_M5C=1 its
 * --help has no --no-use-m5c, so Off cannot be offered. The checks read the command FiberBrowser builds; the run
 * itself is the stand-in's (no FiberHMM run).
 */
import { mkdirSync, mkdtempSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Page } from '@playwright/test';
import { expect, test } from './fixtures/server';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = process.env.FIBERBROWSER_TEST_DIR ? path.resolve(process.env.FIBERBROWSER_TEST_DIR) : path.resolve(HERE, '../../../..');
const FAKE = path.join(REPO_ROOT, 'tests', 'fake_fiberhmm_pipeline.py');
const PYTHON = process.env.FIBERBROWSER_TEST_PYTHON?.trim() || 'python';
const SHOTS = process.env.FIBERBROWSER_CPG_SHOTS?.trim();

test.use({ fixtureBam: 'demo' });

const ENV_KEYS = ['FIBERBROWSER_PIPELINE_COMMAND', 'FIBERBROWSER_JOBS_DIR', 'FIBERBROWSER_NO_CAFFEINATE', 'FAKE_PIPELINE_STEP_S',
  'FAKE_PIPELINE_NO_M5C'];

function useFakePipeline(offSwitch: boolean) {
  const saved: Record<string, string | undefined> = {};
  test.beforeAll(() => {
    for (const key of ENV_KEYS) saved[key] = process.env[key];
    process.env.FIBERBROWSER_PIPELINE_COMMAND = `${PYTHON} ${FAKE}`;
    process.env.FIBERBROWSER_JOBS_DIR = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-jobs-'));
    process.env.FIBERBROWSER_NO_CAFFEINATE = '1';
    process.env.FAKE_PIPELINE_STEP_S = '0.2';
    if (offSwitch) delete process.env.FAKE_PIPELINE_NO_M5C;
    else process.env.FAKE_PIPELINE_NO_M5C = '1';
  });
  test.afterAll(() => {
    for (const key of ENV_KEYS) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  });
}

function inputs() {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'fiberbrowser-e2e-cpg-'));
  const reads = path.join(dir, 'fly_ddda.fastq');
  writeFileSync(reads, '@r1\nACGTACGTAC\n+\nIIIIIIIIII\n@r2\nACGTACGTAC\n+\nIIIIIIIIII\n');
  const fasta = path.join(dir, 'amplicon.fa');
  writeFileSync(fasta, `>amp\n${'ACGT'.repeat(100)}\n`);
  return { reads, fasta, out: path.join(dir, 'FiberHMM runs', 'fly') };
}

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  mkdirSync(SHOTS, { recursive: true });
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`) });
}

/** Reads → reference → DddA, with the options open. */
async function toDddaOptions(page: Page, baseUrl: string, files: ReturnType<typeof inputs>) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(baseUrl);
  await page.waitForLoadState('networkidle');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', {
    detail: { sectionId: 'file', subsectionId: 'file.dafrun' },
  })));
  await page.getByTestId('daf-run-open').click();
  await expect(page.getByTestId('daf-run-dialog')).toBeVisible();
  await page.getByTestId('daf-run-path-input').fill(files.reads);
  await page.getByTestId('daf-run-add-path').click();
  await expect(page.getByTestId('daf-run-sample-name')).toHaveValue('fly_ddda');
  await page.getByTestId('daf-run-next').click();
  await page.getByTestId('daf-run-ref-file').check();
  await page.getByTestId('daf-run-reference-path').fill(files.fasta);
  await page.getByTestId('daf-run-next').click();
  await page.getByTestId('daf-run-enzyme-dddb').click();
  await page.getByTestId('daf-run-options').click();
  await expect(page.getByTestId('daf-run-opt-cpg-mask')).toHaveCount(0);   // DddA only
  await page.getByTestId('daf-run-enzyme-ddda').click();
  await page.getByTestId('daf-run-output').fill(files.out);
  await page.getByTestId('daf-run-auto-open').uncheck();
  await expect(page.getByTestId('daf-run-opt-cpg-mask')).toHaveValue('unmethylated-only');
}

/** The command of the server's check of the run with this CpG mask (the wizard's preview); an earlier check still in
 *  flight is skipped. */
async function checkedCommand(page: Page, policy: string, action: () => Promise<unknown>): Promise<string> {
  const answer = page.waitForResponse(r => {
    if (!r.url().endsWith('/api/pipeline/validate') || r.request().method() !== 'POST') return false;
    try { return JSON.parse(r.request().postData() ?? '{}').options?.cpg_mask_policy === policy; } catch { return false; }
  });
  await action();
  const body = await (await answer).json();
  return String(body.jobs?.[0]?.command ?? '') + (body.errors ?? []).map((e: { message: string }) => `\nERROR ${e.message}`).join('');
}

test.describe('CpG mask (DddA): a pipeline without --no-use-m5c', () => {
  useFakePipeline(false);

  test('Off is shown disabled with a one-line note and never sent', async ({ server, page }) => {
    const files = inputs();
    await toDddaOptions(page, server.baseUrl, files);
    const control = page.getByTestId('daf-run-opt-cpg-mask');
    await expect(control.locator('option[value="off"]')).toHaveJSProperty('disabled', true);
    await expect(control.locator('option[value="off"]')).toHaveText('Off (needs a newer FiberHMM)');
    await expect(page.getByTestId('daf-run-opt-cpg-mask-needs')).toHaveText('Off needs a FiberHMM with --no-use-m5c.');
    const status = await (await page.request.get(`${server.baseUrl}/api/pipeline/status`)).json();
    expect(status.cpg_mask_policies).toEqual(['unmethylated-only', 'methylated-only']);
    const command = await checkedCommand(page, 'methylated-only', () => control.selectOption('methylated-only'));
    expect(command).toContain('--cpg-mask-policy methylated-only');
    await control.scrollIntoViewIfNeeded();
    await shot(page, 'wizard_cpg_mask_no_off');
    const back = await checkedCommand(page, 'unmethylated-only', () => control.selectOption('unmethylated-only'));
    expect(back).not.toContain('--cpg-mask-policy');   // FiberHMM's default: never passed
  });
});

test.describe('CpG mask (DddA): a pipeline with --no-use-m5c (FiberHMM 3.2.2 and 3.3)', () => {
  useFakePipeline(true);

  test('Off reaches the command and the Library re-call carries a chosen mask', async ({ server, page }) => {
    const files = inputs();
    await toDddaOptions(page, server.baseUrl, files);
    const control = page.getByTestId('daf-run-opt-cpg-mask');
    await expect(control.locator('option[value="off"]')).toHaveJSProperty('disabled', false);
    await expect(page.getByTestId('daf-run-opt-cpg-mask-needs')).toHaveCount(0);
    const command = await checkedCommand(page, 'off', () => control.selectOption('off'));
    expect(command).toContain('--no-use-m5c');
    expect(command).not.toContain('--cpg-mask-policy');
    await expect(page.getByTestId('daf-run-opt-cpg-mask-help')).toHaveText('Off: every CpG counts. For organisms without CpG methylation, such as Drosophila.');
    await expect(page.getByTestId('daf-run-opt-m5c')).toBeDisabled();
    await expect(page.getByTestId('daf-run-plan-options')).toContainText('CpG mask off');
    await control.scrollIntoViewIfNeeded();
    await shot(page, 'wizard_cpg_mask_off');

    // The run (the stand-in) records the argv it was given.
    await page.getByTestId('daf-run-submit').click();
    const card = page.getByTestId('daf-run-job').first();
    await expect(card).toHaveAttribute('data-job-status', 'done', { timeout: 30_000 });
    const job = (await (await page.request.get(`${server.baseUrl}/api/pipeline/jobs`)).json()).jobs[0];
    expect(job.command).toContain('--no-use-m5c');

    // Library: the finished run's DddA BAM; re-call with another CpG mask (planned, not started).
    await page.keyboard.press('Escape');
    await expect.poll(async () => {
      const lib = await (await page.request.get(`${server.baseUrl}/api/library`)).json();
      return lib.entries.filter((e: { path: string }) => e.path.endsWith('fly_ddda.fiberhmm.bam')).length;
    }, { timeout: 30_000 }).toBe(1);
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', {
      detail: { sectionId: 'file', subsectionId: 'file.library' },
    })));
    await page.getByTestId('library-open-panel').click();
    const dialog = page.getByTestId('library-dialog');
    await expect(dialog).toBeVisible();
    await dialog.getByTestId('library-row').filter({ hasText: 'fly_ddda' }).first().click();
    const details = dialog.getByTestId('library-details');
    await details.getByTestId('library-recall').click();
    const plan = details.getByTestId('library-recall-plan');
    await expect(plan).toBeVisible();
    const mask = plan.getByTestId('library-recall-cpg-mask');
    await expect(mask.locator('option[value="off"]')).toHaveJSProperty('disabled', false);
    const planned = page.waitForResponse(r => /\/api\/library\/entries\/[^/]+\/recall$/.test(r.url()));
    await mask.selectOption('methylated-only');
    const answer = await (await planned).json();
    expect(JSON.parse((await (await planned).request().postData()) ?? '{}').cpg_mask_policy).toBe('methylated-only');
    expect(answer.success, answer.error).toBe(true);
    await expect(mask).toHaveValue('methylated-only');
    await expect(plan).toContainText('--cpg-mask-policy methylated-only');
    await expect(plan.getByTestId('library-recall-cpg')).toContainText('the original used');
    await mask.scrollIntoViewIfNeeded();
    await shot(page, 'library_recall_cpg_mask');
  });
});
