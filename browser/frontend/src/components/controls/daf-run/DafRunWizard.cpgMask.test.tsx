/**
 * The wizard's "CpG mask (DddA)": a policy (--cpg-mask-policy) or Off (--no-use-m5c). DddA only; FiberHMM's default
 * unless changed; Off offered only when the installed pipeline has it (/api/pipeline/status cpg_mask_policies),
 * otherwise shown disabled with a one-line note; the choice reaches the run request.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ status: vi.fn(), validateRun: vi.fn(), scanReads: vi.fn(), pickFolder: vi.fn() }));
const status = (policies: string[] | null) => ({
  available: true, aligner: { ok: true }, cores: 8, default_cores: 2, current_genome: 'hg38',
  genomes: [{ id: 'hg38', name: 'Human', downloaded: true, loaded: true, fasta: '/tmp/hg38.fa' }],
  output_parent: '/tmp/runs', default_options: { cpg_mask_policy: 'unmethylated-only', use_m5c: 'auto' },
  loaded_references: [], cpg_mask_policies: policies,
});
vi.mock('../../../api/status', () => ({ getStatus: vi.fn(async () => ({ public_mode: false, has_gtf: false, gene_count: 0, track_count: 0 })) }));
vi.mock('../../../api/pipeline', () => ({
  getPipelineStatus: api.status, scanReads: api.scanReads, validateRun: api.validateRun,
  listJobs: vi.fn(async () => ({ jobs: [] })), getJob: vi.fn(), submitRun: vi.fn(), runDatasetQc: vi.fn(),
  cancelJob: vi.fn(), forgetJob: vi.fn(), getJobLog: vi.fn(async () => ''), getJobQc: vi.fn(), retryJob: vi.fn(),
}));
vi.mock('../../../api/files', () => ({
  pickAnyFile: vi.fn(), pickFolder: api.pickFolder, pickFile: vi.fn(), pickDataset: vi.fn(), uploadFile: vi.fn(),
}));

import { DafRunHost } from './DafRunHost';
import { useDafRunStore } from './dafRunStore';
import { useBrowserStore } from '../../../stores/browserStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

describe('New run wizard: CpG mask (DddA)', () => {
  let box: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    box = document.createElement('div');
    document.body.appendChild(box);
    root = createRoot(box);
    useBrowserStore.setState({ publicMode: false });
    useDafRunStore.setState({ open: true, tab: 'new', jobs: [], draft: null, draftSeeded: false });
    api.validateRun.mockImplementation(async () => ({ ok: true, errors: [], warnings: [], jobs: [], output_root: '/tmp/runs/x' }));
    api.scanReads.mockImplementation(async () => ({
      success: true, warnings: [], samples: [{ key: 'k', name: 'fly', order: null, barcode: null, size: 1,
        files: [{ path: '/tmp/fly.fastq', kind: 'fastq', size: 1 }], kinds: ['fastq'] }],
    }));
    api.pickFolder.mockResolvedValue({ success: true, path: '/tmp/reads' });
  });

  afterEach(() => {
    act(() => root.unmount());
    box.remove();
    vi.clearAllMocks();
  });

  const q = (testId: string) => box.querySelector(`[data-testid="${testId}"]`) as HTMLElement | null;
  const click = async (testId: string) => {
    const el = q(testId);
    expect(el, testId).toBeTruthy();
    await act(async () => { el!.click(); });
  };
  const wait = (ms: number) => act(async () => { await new Promise(resolve => setTimeout(resolve, ms)); });
  const select = async (testId: string, value: string) => {
    const el = q(testId) as HTMLSelectElement;
    expect(el, testId).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!.call(el, value);
      el.dispatchEvent(new Event('change', { bubbles: true }));
    });
  };
  const toRunStep = async () => {
    await act(async () => root.render(<DafRunHost />));
    await wait(0);
    await click('daf-run-choose-folder');
    await click('daf-run-next');
    await click('daf-run-next');
  };
  const offOption = () => (q('daf-run-opt-cpg-mask') as HTMLSelectElement).querySelector('option[value="off"]') as HTMLOptionElement;

  it('is shown for DddA only, at FiberHMM\'s default, and Off reaches the request when FiberHMM takes it', async () => {
    api.status.mockImplementation(async () => status(['unmethylated-only', 'methylated-only', 'off']));
    await toRunStep();
    await click('daf-run-enzyme-dddb');
    expect(q('daf-run-opt-cpg-mask')).toBeNull();
    await click('daf-run-enzyme-hia5');
    expect(q('daf-run-opt-cpg-mask')).toBeNull();
    await click('daf-run-enzyme-ddda');
    const control = q('daf-run-opt-cpg-mask') as HTMLSelectElement;
    expect(control.value).toBe('unmethylated-only');
    expect(offOption().disabled).toBe(false);
    expect(offOption().textContent).toBe('Off');
    expect(q('daf-run-opt-cpg-mask-needs')).toBeNull();
    await wait(450);
    expect(api.validateRun.mock.calls.at(-1)![0].options.cpg_mask_policy).toBe('unmethylated-only');

    await select('daf-run-opt-m5c', 'on');
    await select('daf-run-opt-cpg-mask', 'off');
    expect(q('daf-run-opt-cpg-mask-help')!.textContent).toBe('Off: every CpG counts. For organisms without CpG methylation, such as Drosophila.');
    expect((q('daf-run-opt-m5c') as HTMLSelectElement).disabled).toBe(true);
    await wait(450);
    const request = api.validateRun.mock.calls.at(-1)![0];
    expect(request.options.cpg_mask_policy).toBe('off');
    expect(request.options.use_m5c).toBe('off');   // off is --no-use-m5c
    expect((q('daf-run-opt-m5c') as HTMLSelectElement).value).toBe('off');
    expect(q('daf-run-plan-options')?.textContent ?? '').not.toContain('CpG mask switch');

    await select('daf-run-opt-cpg-mask', 'methylated-only');
    expect(q('daf-run-opt-cpg-mask-help')!.textContent).toMatch(/^Methylated regions only: /);
    expect((q('daf-run-opt-m5c') as HTMLSelectElement).value).toBe('auto');   // a policy undoes off
    await wait(450);
    expect(api.validateRun.mock.calls.at(-1)![0].options).toMatchObject({ cpg_mask_policy: 'methylated-only', use_m5c: 'auto' });
  });

  it('without a pipeline that has --no-use-m5c, Off is disabled with a one-line note and never sent', async () => {
    api.status.mockImplementation(async () => status(['unmethylated-only', 'methylated-only']));
    await toRunStep();
    await click('daf-run-enzyme-ddda');
    expect(offOption().disabled).toBe(true);
    expect(offOption().textContent).toBe('Off (needs a newer FiberHMM)');
    expect(q('daf-run-opt-cpg-mask-needs')!.textContent).toBe('Off needs a FiberHMM with --no-use-m5c.');
    expect((q('daf-run-opt-cpg-mask') as HTMLSelectElement).querySelector('option[value="methylated-only"]')!.hasAttribute('disabled')).toBe(false);
    await wait(450);
    expect(api.validateRun.mock.calls.at(-1)![0].options.cpg_mask_policy).toBe('unmethylated-only');
  });
});
