/**
 * The hub's Combinations names why a class has no state in a dataset by what it is (Polish item 2): a SNP of one
 * dataset's scan is "not scanned" in a dataset never scanned there, "not called" in one scanned there with no SNP at
 * the site; a footprint class is a class of another dataset's run. Never "a footprint class" for a variant.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { getFeatureStates } from '../../api/features';
import { useVariantsStore } from '../variants/variantsState';
import { registerSnpUnavailableReason } from '../variants/snpHubProvider';
import { CombosTab } from './CombosTab';
import { registerUnavailableReason, unavailableReason } from './unavailable';

vi.mock('../../api/features', async importOriginal => ({ ...(await importOriginal<typeof import('../../api/features')>()), getFeatureStates: vi.fn() }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const SNP_HIT = { setId: 'browser:snp:A:k1', hitId: 'snp:A:chrT:500:snv:A/G', typeId: 'var.snp', chrom: 'chrT', start: 500, end: 501, hasStates: true,
  stateSpec: { kind: 'snp', alleles: ['A', 'G'], alt: 'G', variantKind: 'snv', length: 1 }, datasets: ['A'], label: 'A/G @ 501' };
const SNP_REF = { kind: 'var-snp', source: SNP_HIT.setId, id: SNP_HIT.hitId, chrom: 'chrT', start: 500, end: 501, label: SNP_HIT.label, hubHit: SNP_HIT };
const REGION_HIT = { ...SNP_HIT, setId: 'hub:0123456789abcdef', hitId: 'r1', typeId: 'region.peak', start: 400, end: 700, datasets: ['A', 'B'], label: 'R1',
  stateSpec: { kind: 'region' } };
const REGION_REF = { kind: 'region-peak', source: REGION_HIT.setId, id: 'r1', chrom: 'chrT', start: 400, end: 700, label: 'R1', hubHit: REGION_HIT };

const scanOf = (dataset: string, snps: Array<{ pos: number }>) => ({ scan_key: `${dataset}|chrT|0|2000|k`, dataset_id: dataset, region: { chrom: 'chrT', start: 0, end: 2000 },
  snps: snps.map(s => ({ id: `chrT:${s.pos}:snv:C/T`, pos: s.pos, kind: 'snv', alleles: ['C', 'T'] })) });

let container: HTMLDivElement;
let root: Root;
const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

beforeEach(() => {
  registerSnpUnavailableReason();
  useVariantsStore.setState({ scans: {}, latest: {} } as never);
  vi.mocked(getFeatureStates).mockResolvedValue({
    features: [
      { kind: 'var-snp', source: SNP_HIT.setId, id: SNP_HIT.hitId, dataset_id: null, datasets: ['A'], label: SNP_HIT.label, span: [500, 501], members: { A: 1 }, evaluated: { A: 2 } },
      { kind: 'region-peak', source: REGION_HIT.setId, id: 'r1', dataset_id: null, datasets: ['A', 'B'], label: 'R1', span: [400, 700], members: { A: 1, B: 1 }, evaluated: { A: 2, B: 2 } },
    ],
    by_dataset: { A: { r1: '11', r2: '00' }, B: { r3: '.1', r4: '.0' } },
  } as never);
  useBrowserStore.setState({
    chrom: 'chrT', start: 0, end: 2000, selectedFeatures: [SNP_REF, REGION_REF] as never,
    datasets: [{ id: 'A', label: 'Sample A', path: '/a.bam', data_type: 'bam' }, { id: 'B', label: 'Sample B', path: '/b.bam', data_type: 'bam' }] as never,
    panels: [],
  } as never);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  registerUnavailableReason('var-snp', null);
});

describe('Combinations: a class missing from a dataset, by what it is', () => {
  it('a SNP of one dataset\'s scan: "not scanned" where the other dataset was never scanned there; never "a footprint class"', async () => {
    act(() => root.render(<CombosTab pairs={false} />));
    await wait(300);
    const line = q('hub-combos-unavailable')!;
    expect(line.textContent).toMatch(/Sample B: not scanned in this dataset/);
    expect(line.textContent).not.toMatch(/footprint class/);
    const cell = document.querySelector('[data-testid="hub-combos-prev"][data-dataset="B"] [data-reason]') as HTMLElement;
    expect(cell.dataset.reason).toBe('not_scanned');
    expect(cell.textContent).toMatch(/not scanned/);
  });

  it('scanned there with no SNP at the site: "not called in this dataset"; called there as its own SNP: says so', async () => {
    useVariantsStore.setState({ scans: { k: scanOf('B', [{ pos: 900 }]) } } as never);
    act(() => root.render(<CombosTab pairs={false} />));
    await wait(300);
    expect(q('hub-combos-unavailable')!.textContent).toMatch(/Sample B: not called in this dataset/);
    expect((document.querySelector('[data-testid="hub-combos-prev"][data-dataset="B"] [data-reason]') as HTMLElement).dataset.reason).toBe('not_called');
    act(() => root.unmount());
    root = createRoot(container);
    useVariantsStore.setState({ scans: { k: scanOf('B', [{ pos: 500 }]) } } as never);
    act(() => root.render(<CombosTab pairs={false} />));
    await wait(300);
    expect(q('hub-combos-unavailable')!.textContent).toMatch(/called in this dataset as its own SNP/);
  });

  it('the words per kind (footprint class, SV, lift difference, graph insertion, any other)', () => {
    registerUnavailableReason('sv', null);   // the plain wording (the Variants feature's resolver reads the SV row)
    const col = (kind: string, extra: Record<string, unknown> = {}) => ({ kind, refs: [{ kind, source: 's', id: 'i', ...extra }] as never });
    expect(unavailableReason(col('fp-class'), 'B').text).toMatch(/footprint class found in another dataset/);
    expect(unavailableReason(col('sv'), 'B').code).toBe('not_called');
    expect(unavailableReason(col('var-diff'), 'B', () => false).code).toBe('not_lifted');
    expect(unavailableReason(col('var-diff'), 'B', () => true).text).toMatch(/not called in this dataset/);
    expect(unavailableReason(col('graph-bubble'), 'B').code).toBe('not_on_graph');
    expect(unavailableReason(col('peaks-peak'), 'B').text).not.toMatch(/footprint|error/i);
  });
});
