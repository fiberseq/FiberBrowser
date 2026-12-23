/**
 * The 3.2.1 Variants panel shell (V1): Find · Inspect · Genotype · Compare hosting 3.2.0's bodies, the moved controls
 * keeping their test ids, the retired lens panel's openers, the rail, and the classic layout (`?variants_classic=1`).
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../plugins/builtinPanels';
import { getGroupedAnalysisPanels } from '../../plugins/registry';
import { useBrowserStore } from '../../stores/browserStore';
import { resetPreviewsForTests } from '../../utils/previewFeatures';
import { buildPaletteItems } from '../../utils/commandPaletteItems';
import { scanSnps, svsInView } from './api';
import { VariantsPanel } from './VariantsPanel';
import { findResponse, findSnpRow, findSvRow, scan, snp } from './variantsTestData';
import { showVariantsPlace, updateVariantsState, useVariantsStore } from './variantsState';
import { svFeatureRef } from './svFeatures';
import {
  VARIANTS_CLASSIC_KEY, initialVariantsClassic, setVariantsClassic, variantsClassic, variantsClassicUrlOverride,
} from './variantsClassicFlag';
import { openHitLink, hitLinkLabel } from '../hub/findTabs';
import { panelPlaceNow } from '../../utils/tutorialAnchors';

vi.mock('./api', async importOriginal => ({
  ...(await importOriginal<typeof import('./api')>()),
  scanSnps: vi.fn(), groupByAlleles: vi.fn(() => new Promise(() => {})), svsInView: vi.fn(),
}));
vi.mock('../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/sharedFetch')>()),
  // Find's merge answers from the fixture; the lens's reads never (the shell, not the lens, is under test).
  fetchJson: vi.fn((url: string) => (String(url).startsWith('/api/variants/find') ? Promise.resolve(FIND()) : new Promise(() => {}))),
}));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const SNPS = [snp(8000, { id: '8000:snv:T/G', ref: 'T', alleles: ['G', 'T'], alt: 'G' }), snp(9000, { id: '9000:snv:A/G' })];
const SV = { id: 'I:9500:300', t: 'I', ref: 9500, len: 300, end: 9500, support: 12, informative: 30, putative: 1, conflicting: 0, ambiguous: 0 };
const DS = [{ id: 'ds1', label: 'snp_demo' }];
const FIND = () => findResponse(DS, [findSnpRow(SNPS[0], DS, { ds1: { carriers: 10, n: 30 } }), findSnpRow(SNPS[1], DS, { ds1: { carriers: 10, n: 30 } }),
  findSvRow({ t: 'I', ref: 9500, len: 300 }, DS, { ds1: { carriers: 13, n: 30 } })]);

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  resetPreviewsForTests(false);
  vi.mocked(scanSnps).mockReset();
  vi.mocked(scanSnps).mockResolvedValue(scan(SNPS));
  vi.mocked(svsInView).mockReset();
  vi.mocked(svsInView).mockResolvedValue({ clusters: [SV] } as never);
  useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
  useBrowserStore.setState({
    chrom: 'chrSNP', start: 7000, end: 11000, showDuplicateReads: false, _historyStack: [], _historyPointer: -1, selectedFeatures: [],
    datasets: [{ id: 'ds1', label: 'snp_demo', path: '/x.bam', data_type: 'bam' }],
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
  act(() => root.unmount());
  container.remove();
  setVariantsClassic(false, false);
});

const q = (id: string) => container.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
const tabKeys = () => [...container.querySelectorAll('[data-analysis-tab]')].map(e => (e as HTMLElement).dataset.analysisTab);
const variantsPanel = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants');

describe('the Variants shell (3.2.1)', () => {
  it('has four tabs, Find · Inspect · Genotype · Compare, and opens on Find › All (the pooled table)', async () => {
    act(() => root.render(<VariantsPanel />));
    expect(tabKeys()).toEqual(['find', 'inspect', 'genotype', 'compare']);
    expect(q('variants-panel')?.dataset.tab).toBe('find');
    expect(q('variants-panel')?.dataset.findKind).toBe('all');
    // The header: Known limitations; the kind chips of the sources an aligned BAM has (no lifted dataset, no graph).
    expect(q('variants-limitations')).not.toBeNull();
    expect([...container.querySelectorAll('[data-variants-kind]')].map(e => (e as HTMLElement).dataset.variantsKind)).toEqual(['all', 'snps', 'indels', 'svs', 'insertions']);
    // A tab click writes the 3.2.1 place.
    act(() => (container.querySelector('[data-analysis-tab="genotype"]') as HTMLElement).click());
    expect(variantsPanel()?.variants?.tab).toBe('genotype');
    expect(q('variants-panel')?.dataset.tab).toBe('genotype');
  });

  it('keeps every moved control\'s test id (design §4) in its new home', async () => {
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { selected: [SNPS[0].id] } } : p)) }));
    act(() => root.render(<VariantsPanel />));
    await wait(650);
    // Find (the pooled table): the scan, its filters under Filters ▸, the table with SNP rows and SV rows.
    act(() => showVariantsPlace({ tab: 'find', findKind: 'snps' }));
    await wait(450);
    for (const id of ['variants-snps', 'variants-scan', 'variants-auto', 'variants-table', 'variants-row', 'variants-selected', 'variants-summary']) {
      expect(q(id), id).not.toBeNull();
    }
    expect(q('variants-filters')).toBeNull();
    act(() => q('variants-filters-fold-toggle')!.click());
    for (const id of ['variants-filters', 'variants-min-maf', 'variants-min-depth', 'variants-show-failing']) expect(q(id), id).not.toBeNull();
    // Split / Group are on Genotype (and the row menu), not on the list.
    expect(q('variants-split')).toBeNull();
    expect(q('variants-group')).toBeNull();
    expect(q('variants-to-genotype')).not.toBeNull();
    // Find › SVs: its rows; the row menu holds the lens, Inspect difference and SNP alleles; Evidence ▸ the boxes.
    act(() => showVariantsPlace({ tab: 'find', findKind: 'svs' }));
    await wait(450);
    for (const id of ['variants-svs', 'variants-sv', 'variants-sv-select', 'variants-sv-name', 'variants-sv-carriers', 'variants-svs-notice']) {
      expect(q(id), id).not.toBeNull();
    }
    act(() => q('variants-find-row-menu')!.click());
    for (const id of ['variants-sv-lens', 'variants-sv-inspect-difference', 'variants-sv-linkage', 'variants-find-split', 'variants-find-group']) {
      expect(document.querySelector(`[data-testid="${id}"]`), id).not.toBeNull();
    }
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    expect(q('variants-sv-combo')).toBeNull();
    expect(container.textContent).not.toMatch(/Include putative carriers/);
    act(() => q('variants-evidence-toggle')!.click());
    expect(container.textContent).toMatch(/Include putative carriers/);
    // Genotype (V5): the input chips, the source radio, the options, the genotype groups' actions (3.2.0's
    // Combinations, SNP Split / Group and SV combo, one table). Group / Split carry 3.2.0's test ids for the same input.
    act(() => showVariantsPlace({ tab: 'genotype' }));
    act(() => { updateVariantsState({ selected: [] }); useBrowserStore.getState().setSelectedFeatures([]); });
    for (const id of ['variants-combos', 'variants-genotype-chips', 'variants-source-selected', 'variants-source-informative', 'variants-source-hp',
      'variants-source-haplotype', 'variants-sv-require-all', 'variants-min-fraction', 'variants-label-h1h2', 'variants-genotype-policy',
      'variants-combos-group', 'variants-combos-split', 'variants-genotype-select', 'variants-genotype-keep', 'variants-genotype-clear', 'variants-notice']) {
      expect(q(id), id).not.toBeNull();
    }
    act(() => useBrowserStore.getState().setSelectedFeatures([svFeatureRef({ t: 'I', ref: 9_467_038, len: 9_211 }, useBrowserStore.getState().datasets[0]?.id ?? 'ds1', useBrowserStore.getState().chrom)]));
    for (const id of ['variants-sv-combo-group', 'variants-sv-combo-split', 'variants-genotype-one', 'variants-genotype-carrier-split']) expect(q(id), id).not.toBeNull();
    act(() => useBrowserStore.getState().setSelectedFeatures([]));
    act(() => updateVariantsState({ selected: ['9000:snv:A/G'] }));
    for (const id of ['variants-split', 'variants-group']) expect(q(id), id).not.toBeNull();
    act(() => updateVariantsState({ selected: [] }));
    expect(container.textContent).toMatch(/Group reads by/);
    // Inspect › Reads: the lens body (Insertions in view is Find › Insertions).
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }));
    expect(q('insertion-lens')).not.toBeNull();
    expect(q('variants-inspect-view')).not.toBeNull();
    act(() => showVariantsPlace({ tab: 'find', findKind: 'insertions' }));
    await wait(450);
    expect(q('insertion-lens-list')).not.toBeNull();
    expect(q('insertion-lens-list')?.querySelector('[data-testid="variants-sv"]')).not.toBeNull();
    // Header Clear.
    expect(q('variants-clear')).not.toBeNull();
  });

  it('Inspect (V4): Reads · Graph · Sequence · Evidence; previews off hide Graph and say why; Evidence docks the Difference inspector', async () => {
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'inspect' }));
    // Previews off: Graph is hidden and a line says why.
    expect([...container.querySelectorAll('[data-testid="variants-inspect-view"] [data-inspect-view]')].map(e => (e as HTMLElement).dataset.inspectView))
      .toEqual(['reads', 'sequence', 'evidence']);
    expect(q('variants-inspect-previews-off')?.textContent).toMatch(/Previews off/);
    act(() => resetPreviewsForTests(true));
    expect([...container.querySelectorAll('[data-testid="variants-inspect-view"] [data-inspect-view]')].map(e => (e as HTMLElement).dataset.inspectView))
      .toEqual(['reads', 'graph', 'sequence', 'evidence']);
    expect(q('variants-inspect-previews-off')).toBeNull();
    act(() => q('variants-inspect-view-graph')!.click());
    expect(variantsPanel()?.variants?.inspect).toEqual({ view: 'graph' });
    expect(q('variants-inspect-graph')?.textContent).toMatch(/paths/);
    act(() => q('variants-inspect-view-evidence')!.click());
    expect(q('variants-evidence-empty')?.textContent).toMatch(/Nothing inspected yet/);
    // Find › SVs › Inspect difference: Inspect › Evidence on that SV (the focus), the Difference inspector docked there.
    act(() => showVariantsPlace({ tab: 'find', findKind: 'svs' }));
    await wait(450);
    act(() => q('variants-find-row-menu')!.click());
    act(() => (document.querySelector('[data-testid="variants-sv-inspect-difference"]') as HTMLElement).click());
    await wait(20);
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' }, focus: { kind: 'sv', id: 'I:9500:300' } });
    const docked = container.querySelector('[data-testid="variants-inspect-evidence"] [data-testid="difference-inspector"]') as HTMLElement | null;
    expect(docked?.dataset.docked).toBe('true');
    expect(document.querySelectorAll('[data-testid="difference-inspector"]').length).toBe(1);
    expect(q('variants-sv-linkage')).not.toBeNull();
    expect(q('variants-focus')?.textContent).toMatch(/INS/);
    // An insertion row's lens: Inspect › Reads with the insertion as the focus.
    act(() => showVariantsPlace({ tab: 'find', findKind: 'svs' }));
    await wait(450);
    act(() => q('variants-find-row-menu')!.click());
    act(() => (document.querySelector('[data-testid="variants-sv-lens"]') as HTMLElement).click());
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, focus: { kind: 'sv', id: 'I:9500:300' } });
    expect(variantsPanel()?.insertionLens).toMatchObject({ ref: 9500, len: 300, datasetId: 'ds1' });
    expect(q('variants-lens')?.dataset.lensTab).toBe('lens');
  });

  it('Compare with nothing compared names the ways in', () => {
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: undefined }));
    expect(q('variants-compare-empty')?.textContent).toMatch(/Quantify this insertion/);
    expect(q('variants-compare-placeholder')).toBeNull();
  });

  it('the shared evidence policy: one object, 3.2.0\'s boxes written beside it', async () => {
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'find', findKind: 'svs' }));
    act(() => q('variants-evidence-toggle')!.click());
    const box = [...container.querySelectorAll('[data-testid="variants-evidence-boxes"] input')][2] as HTMLInputElement;
    act(() => box.click());
    expect(variantsPanel()?.variants).toMatchObject({
      policy: { includePutative: true, includeConflicting: false, includeAmbiguous: true, includeDuplicates: false, includeQcFail: false },
      includePutative: true, includeConflicting: false, includeAmbiguous: true,
    });
  });
});

describe('the classic layout (?variants_classic=1)', () => {
  it('is 3.2.0\'s: SNPs / Combinations / SVs, Split and Group on the SNPs tab, the SV combo bar on SVs', async () => {
    setVariantsClassic(true, false);
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { selected: [SNPS[0].id] } } : p)) }));
    act(() => root.render(<VariantsPanel />));
    await wait(650);
    expect(tabKeys()).toEqual(['snps', 'combos', 'svs']);
    expect(q('variants-panel')?.dataset.layout).toBe('classic');
    expect(q('variants-split')).not.toBeNull();
    expect(q('variants-group')).not.toBeNull();
    act(() => (container.querySelector('[data-analysis-tab="svs"]') as HTMLElement).click());
    await wait(450);
    expect(q('variants-sv-combo')).not.toBeNull();
    expect(container.textContent).toMatch(/Include putative carriers/);
    expect(q('variants-sv-lens')?.textContent).toBe('Open in lens');
    // Its tab is stored as a 3.2.1 place, so the default layout opens at the same place.
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'find', findKind: 'svs' });
    act(() => (container.querySelector('[data-analysis-tab="combos"]') as HTMLElement).click());
    expect(variantsPanel()?.variants?.tab).toBe('genotype');
    expect(q('variants-panel')?.dataset.tab).toBe('combos');
    expect(q('variants-combos')).not.toBeNull();
  });

  it('shows a 3.2.0 session\'s tab (legacy value) in both layouts', () => {
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { tab: 'svs' } } : p)) }));
    act(() => root.render(<VariantsPanel />));
    expect(q('variants-panel')?.dataset.tab).toBe('find');
    expect(q('variants-panel')?.dataset.findKind).toBe('svs');
    act(() => setVariantsClassic(true, false));
    expect(q('variants-panel')?.dataset.tab).toBe('svs');
    act(() => updateVariantsState({ tab: 'combos' }));
    expect(q('variants-panel')?.dataset.tab).toBe('combos');
  });

  it('the flag: the URL wins and is remembered on this origin; off by default', () => {
    localStorage.clear();
    expect(variantsClassicUrlOverride('?variants_classic=1')).toBe(true);
    expect(variantsClassicUrlOverride('?variants_classic=off')).toBe(false);
    expect(variantsClassicUrlOverride('?hub_workspace=0')).toBeNull();
    expect(initialVariantsClassic('')).toBe(false);
    expect(initialVariantsClassic('?variants_classic=1')).toBe(true);
    expect(localStorage.getItem(VARIANTS_CLASSIC_KEY)).toBe('on');
    expect(initialVariantsClassic('')).toBe(true);
    expect(initialVariantsClassic('?variants_classic=0')).toBe(false);
    expect(localStorage.getItem(VARIANTS_CLASSIC_KEY)).toBeNull();
    // Independent of the hub workspace's escape hatch.
    expect(initialVariantsClassic('?hub_workspace=0')).toBe(false);
    setVariantsClassic(true);
    expect(variantsClassic()).toBe(true);
    expect(localStorage.getItem(VARIANTS_CLASSIC_KEY)).toBe('on');
  });
});

describe('retired openers and the rail', () => {
  const vars = () => getGroupedAnalysisPanels().find(g => g.group === 'variants')?.plugins.map(p => p.contentType) ?? [];

  it('the VARS group holds Variants only; classic brings back the lens and Graph view tiles', () => {
    resetPreviewsForTests(true);
    expect(vars()).toEqual(['variants']);
    setVariantsClassic(true, false);
    expect(vars()).toEqual(['variants', 'insertion-lens', 'graph-view']);
    setVariantsClassic(false, false);
    resetPreviewsForTests(false);
    expect(vars()).toEqual(['variants']);
  });

  it('⌘K keeps "Insertion lens" (→ Variants › Inspect) and "Graph view" (the graph view kind)', () => {
    resetPreviewsForTests(true);
    const items = buildPaletteItems(() => {});
    expect(items.some(i => i.id === 'panel:insertion-lens')).toBe(true);
    expect(items.some(i => i.id === 'panel:graph-view')).toBe(true);
    useBrowserStore.setState({ panels: [] } as never);
    items.find(i => i.id === 'panel:insertion-lens')!.run();
    const panels = useBrowserStore.getState().panels;
    expect(panels.map(p => p.contentType)).toEqual(['variants']);
    expect(panels[0].variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' } });
    resetPreviewsForTests(false);
  });

  it('openAnalysisPanel(\'insertion-lens\') opens Variants › Inspect › Reads; classic opens the lens panel', () => {
    useBrowserStore.setState({ panels: [] } as never);
    useBrowserStore.getState().openAnalysisPanel('insertion-lens' as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['variants']);
    setVariantsClassic(true, false);
    useBrowserStore.getState().openAnalysisPanel('insertion-lens' as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['variants', 'insertion-lens']);
  });

  it('a hub hit link (var.sv) opens Variants at Inspect with the hit as the focus', () => {
    useBrowserStore.setState({ panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] } as never);
    const focus = { kind: 'sv', source: 'ds1', id: 'I:9500:300', datasetId: 'ds1', chrom: 'chrSNP' };
    expect(hitLinkLabel({ panel: 'variants', payload: { focus } })).toBe('Inspect in Variants');
    openHitLink({ panel: 'variants', payload: { focus } });
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, focus: { id: 'I:9500:300' } });
    expect(variantsPanel()?.insertionLens).toMatchObject({ ref: 9500, len: 300 });
    // A deletion: Inspect › Evidence.
    openHitLink({ panel: 'variants', payload: { focus: { ...focus, id: 'D:9000:1200' } } });
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' }, focus: { id: 'D:9000:1200' } });
    // Classic: the panel, as in 3.2.0.
    setVariantsClassic(true, false);
    expect(hitLinkLabel({ panel: 'variants', payload: { focus } })).toBe('Open in its panel');
  });

  it('copilot and tutorial steps naming the lens panel go to Variants › Inspect', () => {
    expect(panelPlaceNow('insertion-lens', 'identify')).toEqual({ panel: 'variants', tab: 'inspect' });
    expect(panelPlaceNow('insertion-lens', 'insertions')).toEqual({ panel: 'variants', tab: 'find' });
    expect(panelPlaceNow('cluster-detail', 'overview')).toEqual({ panel: 'cluster-detail', tab: 'overview' });
    setVariantsClassic(true, false);
    expect(panelPlaceNow('insertion-lens', 'lens')).toEqual({ panel: 'insertion-lens', tab: 'lens' });
  });
});
