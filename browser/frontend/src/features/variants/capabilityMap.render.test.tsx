/**
 * Design §4 (the capability map): 3.2.0 controls whose test id lived only in the classic bodies (SnpTab, SvTab,
 * CombosTab) are reachable at their 3.2.1 home, with the capability behind them, and the classic layout
 * (`?variants_classic=1`) still has each of them.
 *
 * Find: variants-filters (Filters ▸), variants-kind-filter (the kind chips), variants-daf-safe / variants-daf-noref
 * (the SNP rows' DAF-safe status and the no-reference line), variants-sv-list (the SV rows, kind SVs).
 * Genotype: variants-partial (Require calls at all, inverted), variants-combos-needs-bam, variants-combos-notice,
 * variants-combos-too-many-svs.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../plugins/builtinPanels';
import { useBrowserStore } from '../../stores/browserStore';
import { groupByAlleles, scanSnps, svsInView } from './api';
import { VariantsPanel } from './VariantsPanel';
import { VARIANT_LAYER_NEEDS_BAM } from './CombosTab';
import { findResponse, findSnpRow, findSvRow, scan, snp } from './variantsTestData';
import { showVariantsPlace, updateVariantsState, useVariantsStore } from './variantsState';
import { svFeatureRef } from './svFeatures';
import { setVariantsClassic } from './variantsClassicFlag';
import { useGenotypeStore } from './genotypeActions';
import { clearPoolScans } from './useVariantFind';
import { forgetPanelMemory } from '../panelMemory';

vi.mock('./api', async importOriginal => ({
  ...(await importOriginal<typeof import('./api')>()),
  scanSnps: vi.fn(), groupByAlleles: vi.fn(() => new Promise(() => {})), svsInView: vi.fn(),
}));
vi.mock('../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/sharedFetch')>()),
  fetchJson: vi.fn((url: string, init?: RequestInit) => {
    if (String(url).startsWith('/api/variants/find')) return Promise.resolve(FIND());
    if (String(url).includes('/api/variants/genotype') && genotypeReply) {
      genotypeCalls.push(JSON.parse(String(init?.body ?? '{}')));
      return Promise.resolve(genotypeReply());
    }
    return new Promise(() => {});
  }),
}));
let genotypeReply: (() => unknown) | null = null;
const genotypeCalls: any[] = [];

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

// A DAF-seq scan without a reference: one DAF-safe call, one that may be deamination, one small indel.
const SAFE = snp(8000, { id: '8000:snv:C/T', ref: 'C', alleles: ['C', 'T'], alt: 'T', daf_safe: true, daf_reason: 'both conversion directions' });
const DEAM = snp(8500, { id: '8500:snv:G/A', ref: 'G', alleles: ['G', 'A'], alt: 'A', daf_safe: false, daf_reason: 'one conversion direction only' });
const INDEL = snp(9000, { id: '9000:del:ref/-2', kind: 'del', ref: 'ref', alleles: ['ref', '-2'], alt: '-2', length: 2 });
const SNPS = [SAFE, DEAM, INDEL];
const DAF_SCAN = () => scan(SNPS, { mode: 'daf', reference: 'none', chemistry: 'DddA', directions: { CT: 20, GA: 15, none: 0 } });
const SV = { id: 'I:9500:300', t: 'I', ref: 9500, len: 300, end: 9500, support: 12, informative: 30, putative: 1, conflicting: 0, ambiguous: 0 };
const DS = [{ id: 'ds1', label: 'Sample A' }];
const FIND = () => findResponse(DS, [
  findSnpRow(SAFE, DS, { ds1: { carriers: 10, n: 30 } }), findSnpRow(DEAM, DS, { ds1: { carriers: 9, n: 30 } }),
  findSvRow({ t: 'I', ref: 9500, len: 300 }, DS, { ds1: { carriers: 13, n: 30 } }),
]);
const svRef = (ref: number) => svFeatureRef({ t: 'I', ref, len: 300 }, 'ds1', 'chrSNP');

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  clearPoolScans();
  forgetPanelMemory('variants');
  vi.mocked(scanSnps).mockReset();
  vi.mocked(scanSnps).mockResolvedValue(DAF_SCAN());
  vi.mocked(svsInView).mockReset();
  vi.mocked(svsInView).mockResolvedValue({ clusters: [SV] } as never);
  useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
  useGenotypeStore.setState({ last: null });
  useBrowserStore.setState({
    chrom: 'chrSNP', start: 7000, end: 11000, showDuplicateReads: false, _historyStack: [], _historyPointer: -1, selectedFeatures: [],
    datasets: [{ id: 'ds1', label: 'Sample A', path: '/x.bam', data_type: 'bam' }],
    panels: [
      { id: 'p1', contentType: 'dataset', datasetId: 'ds1', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 },
    ],
  } as any);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  genotypeReply = null;
  act(() => root.unmount());
  container.remove();
  setVariantsClassic(false, false);
});

const q = (id: string) => container.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
const variants = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants')?.variants;
const stubGenotype = (reply: () => unknown) => {
  genotypeReply = reply;
  genotypeCalls.length = 0;
  return genotypeCalls;
};

describe('design §4: 3.2.0 test ids at their 3.2.1 homes', () => {
  it('Find: Filters ▸, the kind chips, the SNP rows\' DAF-safe status, no-reference line and the SV rows', async () => {
    act(() => root.render(<VariantsPanel />));
    await wait(700);
    // Show All / SNPs / Indels → the kind chips (variants-kind stays).
    const kinds = q('variants-kind-filter');
    expect(kinds).not.toBeNull();
    expect(kinds!.querySelector('[data-testid="variants-kind"]')).not.toBeNull();
    expect([...kinds!.querySelectorAll('[data-variants-kind]')].map(e => (e as HTMLElement).dataset.variantsKind)).toEqual(expect.arrayContaining(['all', 'snps', 'indels']));
    act(() => (kinds!.querySelector('[data-variants-kind="indels"]') as HTMLElement).click());
    expect(variants()?.findKind).toBe('indels');
    // Filters ▸: the SNP filters under the fold.
    expect(q('variants-filters')).toBeNull();
    act(() => q('variants-filters-fold-toggle')!.click());
    expect(q('variants-filters')?.querySelector('[data-testid="variants-min-maf"]')).not.toBeNull();
    // SNPs: each row says whether its call is DAF-safe (3.2.0's DAF-safe column), with why.
    act(() => showVariantsPlace({ tab: 'find', findKind: 'snps' }));
    await wait(450);
    const daf = (id: string) => container.querySelector(`[data-snp="${id}"] [data-testid="variants-daf-safe"]`) as HTMLElement | null;
    expect(daf(SAFE.id)?.dataset.safe).toBe('true');
    expect(daf(SAFE.id)?.textContent).toMatch(/DAF-safe/);
    expect(daf(SAFE.id)?.title).toBe('both conversion directions');
    expect(daf(DEAM.id)?.dataset.safe).toBe('false');
    expect(daf(DEAM.id)?.textContent).toMatch(/deamination\?/);
    // No reference: no C>T / G>A call can be DAF-safe (said beside the scan summary).
    expect(q('variants-daf-noref')?.textContent).toMatch(/load the genome/);
    // SVs: the SV rows' list (its stale flag as 3.2.0's).
    act(() => showVariantsPlace({ tab: 'find', findKind: 'svs' }));
    await wait(450);
    expect(q('variants-sv-list')?.querySelector('[data-testid="variants-sv"]')).not.toBeNull();
    expect(q('variants-sv-list')?.dataset.stale).toBeUndefined();
  });

  it('Find without DAF data: no DAF-safe badge and no no-reference line', async () => {
    vi.mocked(scanSnps).mockResolvedValue(scan(SNPS));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'find', findKind: 'snps' }));
    await wait(700);
    expect(container.querySelector('[data-snp] [data-testid="variants-row"], [data-testid="variants-row"]')).not.toBeNull();
    expect(q('variants-daf-safe')).toBeNull();
    expect(q('variants-daf-noref')).toBeNull();
  });

  it('Genotype: Require calls at all (variants-partial, inverted), too many SVs, a var-layer dataset needs its BAM, the notice line', async () => {
    const calls = stubGenotype(() => ({
      source: 'selected', policy: {}, columns: [], region: { chrom: 'chrSNP', start: 7000, end: 11000 }, notes: [], table: [],
      datasets: [{ dataset_id: 'ds1', engine: null, groups: [], n_reads: 0, covering: 0, distinct: 0, threshold: 0, phase: null, notes: [VARIANT_LAYER_NEEDS_BAM] }],
    }));
    act(() => root.render(<VariantsPanel />));
    await wait(700);
    act(() => showVariantsPlace({ tab: 'genotype' }));
    // variants-partial: 3.2.0's "Partial coverage" is "Require calls at all selected" off.
    const partial = q('variants-partial');
    expect(partial?.querySelector('[data-testid="variants-sv-require-all"]')).not.toBeNull();
    expect(partial?.dataset.partial).toBe('false');
    act(() => (partial!.querySelector('input') as HTMLInputElement).click());
    expect(q('variants-partial')?.dataset.partial).toBe('true');
    expect(variants()?.combo).toMatchObject({ partial: true });
    // More than 4 SVs / differences selected: said, nothing asked.
    act(() => useBrowserStore.getState().setSelectedFeatures([9100, 9200, 9300, 9400, 9500].map(svRef)));
    await wait(450);
    expect(q('variants-combos-too-many-svs')?.textContent).toMatch(/5 SVs/);
    expect(calls).toHaveLength(0);
    // A SNP with an SV on a FiberHMM var-layer dataset: the engine's note, under 3.2.0's id.
    act(() => { useBrowserStore.getState().setSelectedFeatures([svRef(9500)]); updateVariantsState({ selected: [SAFE.id] }); });
    await wait(450);
    expect(q('variants-combos-too-many-svs')).toBeNull();
    expect(calls.length).toBeGreaterThan(0);
    expect(q('variants-combos-needs-bam')?.textContent).toBe(VARIANT_LAYER_NEEDS_BAM);
    // The notice line: what the last action did.
    act(() => useGenotypeStore.getState().note({ origin: 'genotype', action: 'group', title: 'SNP C/T', at: Date.now(), message: 'Grouped 30 reads' }));
    expect(q('variants-combos-notice')?.textContent).toMatch(/Grouped 30 reads/);
    expect(q('variants-notice')?.contains(q('variants-combos-notice'))).toBe(true);
  });
});

describe('design §4: the classic layout keeps them', () => {
  it('SNPs, SVs and Combinations tabs', async () => {
    act(() => setVariantsClassic(true, false));
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { tab: 'snps' } } : p)) }));
    act(() => root.render(<VariantsPanel />));
    await wait(700);
    expect(q('variants-snps')).not.toBeNull();
    act(() => q('variants-filters-toggle')!.click());
    expect(q('variants-filters')).not.toBeNull();
    expect(q('variants-kind-filter')).not.toBeNull();
    expect(q('variants-daf-safe')).not.toBeNull();
    expect(q('variants-daf-noref')).not.toBeNull();
    act(() => showVariantsPlace({ tab: 'svs' as never }));
    await wait(450);
    expect(q('variants-sv-list')).not.toBeNull();
    // Combinations: Group in this panel says what it did on the notice line.
    vi.mocked(groupByAlleles).mockResolvedValue({
      groups: [{ id: 0, key: 'T', label: 'T', alleles: ['T'], count: 10, kind: 'combo' }, { id: 1, key: 'C', label: 'C', alleles: ['C'], count: 20, kind: 'combo' }],
      assignments: Object.fromEntries(Array.from({ length: 30 }, (_, i) => [`r${i}`, i < 10 ? 0 : 1])), n_reads: 30, covering: 30, threshold: 3, distinct: 2,
      snps: [SAFE.id], phase: null, tags: null, scan_key: 'k1', dataset_id: 'ds1', region: { chrom: 'chrSNP', start: 7000, end: 11000 }, mode: 'daf',
    } as never);
    act(() => showVariantsPlace({ tab: 'combos' as never }));
    act(() => updateVariantsState({ selected: [SAFE.id] }));
    expect(q('variants-partial')).not.toBeNull();
    await wait(500);
    await act(async () => { q('variants-combos-group')!.click(); });
    await wait(50);
    expect(q('variants-combos-notice')?.textContent).toBeTruthy();
    vi.mocked(groupByAlleles).mockClear();
    act(() => useBrowserStore.getState().setSelectedFeatures([9100, 9200, 9300, 9400, 9500].map(svRef)));
    expect(q('variants-combos-too-many-svs')).not.toBeNull();
    // A FiberHMM var-layer dataset: SNPs with SVs need the BAM.
    act(() => {
      useBrowserStore.setState(s => ({ datasets: s.datasets.map(d => ({ ...d, data_type: 'bigbed', companion_layers: { var: ['/x.var.bb'] } })) } as any));
      useBrowserStore.getState().setSelectedFeatures([svRef(9500)]);
    });
    expect(q('variants-combos-needs-bam')).not.toBeNull();
    expect(vi.mocked(groupByAlleles)).not.toHaveBeenCalled();
  });
});
