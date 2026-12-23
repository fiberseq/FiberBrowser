/**
 * Variants › Compare (3.2.1 V6): the docked graph Quantify card (and its classic floating host), the native SV / lift
 * difference bounds and comparisons, the refusal for graph deletions and replacements, the routing of "Quantify this
 * insertion…", and the hub hand-offs.
 */
import '../../testSetup';
import fs from 'node:fs';
import path from 'node:path';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../../plugins/builtinPanels';
import { useBrowserStore } from '../../../stores/browserStore';
import { resetPreviewsForTests } from '../../../utils/previewFeatures';
import { fetchGraphQuant, type GraphFeatureRef, type GraphQuantResponse } from '../../graphPanel/carriers/api';
import { registerGraphQuantState } from '../../graphPanel/carriers/store';
import { GraphQuantCard, clearQuantOutcomeCache } from '../../graphPanel/carriers/GraphQuantCard';
import { openGraphQuantFor } from '../../graphPanel/carriers/menu';
import { setGraphQuantRouter } from '../../graphPanel/carriers/quantRoute';
import { routeToVariantsCompare } from '../variantsOpeners';
import { VariantsPanel } from '../VariantsPanel';
import { effectiveEvidencePolicy, showVariantsPlace, updateVariantsState } from '../variantsState';
import { svFeatureRef } from '../svFeatures';
import { setVariantsClassic } from '../variantsClassicFlag';
import { graphSelectionRef } from '../variantsMigration';
import { usePendingAssocSeed } from '../../hub/assocSeedStore';
import { aliasesOfRow, compareAliases, compareAliasIdentity, compareDatasets, compareState, compareSubject, effectivePart, graphFeatureOfRef, GRAPH_REFUSAL,
  normalizeVariantQuantSettings, variantQuantBody } from './compareModel';
import { handOffAssociate, handOffDifferential, handOffQuantify, withHubHit } from './compareHandoffs';

vi.mock('../../graphPanel/carriers/api', async original => ({ ...(await original<typeof import('../../graphPanel/carriers/api')>()), fetchGraphQuant: vi.fn() }));
vi.mock('../../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../../api/sharedFetch')>()),
  fetchJson: vi.fn(() => new Promise(() => {})),
}));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
registerGraphQuantState();

const ROOT = path.resolve(__dirname, '../../../../../..');
const c = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/graph_input.json'), 'utf8')).cases[0];
const v = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/variant_input.json'), 'utf8')).cases[0];
const REV = { package: 'p', graph: 'g', db: 'd', maps: 'm' };
const gref: GraphFeatureRef = { registrationId: 'g1', revisions: REV, target: 'grch38_chr3', contig: 'chr3', position: 1100, bp: 310 };
const graphAnswer = (): GraphQuantResponse => ({
  feature: { id: 'ins:A', contig: 'chr3', position: 1100, bp: 310, zygosity: 'heterozygous' } as never,
  options: {}, comparison: 'carriers-datasets', measures: c.defs,
  data: Object.fromEntries(Object.entries(c.units).map(([k, u]) => [k, { units: u as Record<string, number[]> }])),
  groups: c.groups, assignments: c.assignments, boundsBp: c.boundsBp, observations: [],
  counts: { carrier: 7, 'non-carrier': 5, 'not covering': 1 }, notes: [], header: ['A header'],
  profile: { axis: 'scaled', allele_bp: 310, flank: 100, bins: [], series: [] },
});
const variantAnswer = () => ({
  variant: { kind: 'insertion', id: 'I:14000:400', bp: 400 }, feature: { id: 'I:14000:400', contig: 'chrSV', position: 14000, bp: 400 },
  options: {}, comparison: 'carriers-datasets', measures: v.defs,
  data: Object.fromEntries(Object.entries(v.units).map(([k, u]) => [k, { units: u as Record<string, number[]> }])),
  groups: v.groups, assignments: v.assignments, boundsBp: v.boundsBp, noComparison: false, observations: [],
  counts: { carrier: 9, 'non-carrier': 10, 'not covering': 0 }, notes: [], header: ['Insertion'],
  profile: { axis: 'scaled', allele_bp: 400, flank: 500, bins: [], series: [] }, parts: ['interior', 'site', 'junction', 'flanks'],
});
const SEL = { panelId: 'host', registrationId: 'g1', revisions: REV, targetBinding: 'grch38_chr3', contig: 'chr3', locusKey: 'L1',
  target: { start: 1100, end: 1100 }, alleles: [{ bp: 310 }], what: 'insertion' } as never;

let container: HTMLDivElement;
let root: Root;
const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
const flush = () => act(async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); });
const variantsPanel = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants');

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  resetPreviewsForTests(true);
  clearQuantOutcomeCache();
  vi.mocked(fetchGraphQuant).mockReset();
  vi.mocked(fetchGraphQuant).mockResolvedValue(graphAnswer());
  usePendingAssocSeed.setState({ seed: null });
  useBrowserStore.setState(s => ({
    chrom: 'chrSV', start: 13000, end: 15000, selectedFeatures: [], _historyStack: [], _historyPointer: -1,
    datasets: [{ id: 'ds1', label: 'Sample A aligned', path: '/x.bam', data_type: 'bam' }, { id: 'ds2', label: 'Sample B', path: '/y.bam', data_type: 'bam' }],
    panels: [
      { id: 'p1', contentType: 'dataset', datasetId: 'ds1', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'p2', contentType: 'dataset', datasetId: 'ds2', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 },
    ],
    graphQuant: { ...s.graphQuant, open: null },
  }) as any);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  setGraphQuantRouter(null);
  setVariantsClassic(false, false);
  vi.unstubAllGlobals();
});

describe('Compare: what is compared', () => {
  it('an SV, a deletion, a lift difference, a graph insertion, a refused graph bubble, a SNP, nothing', () => {
    const ins = svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV');
    const st = compareState({});
    const a = compareSubject(st, ins, false);
    expect(a).toMatchObject({ kind: 'variant', deletion: false, request: { kind: 'sv', dataset_id: 'ds1', sv: { t: 'I', ref: 14000, len: 400 } } });
    const del = compareSubject(st, svFeatureRef({ t: 'D', ref: 10000, len: 1503 }, 'ds1', 'chrSV'), false);
    expect(del).toMatchObject({ kind: 'variant', deletion: true, request: { sv: { t: 'D', end: 11503 } } });
    const diff = { kind: 'var-diff', source: 'browser:diff:lift', id: 'd1', chrom: 'chrSV', start: 14000, end: 14000, label: 'MAT insertion',
      hubHit: { stateSpec: { kind: 'difference', target: { target_id: 'd1', ref_start: 14000, ref_end: 14000, alt_bp: 300 } } } } as never;
    expect(compareSubject(st, diff, false)).toMatchObject({ kind: 'variant', deletion: false, request: { kind: 'difference', dataset_id: 'lift', target: { alt_bp: 300 } } });
    const bubble = graphSelectionRef(SEL)!;
    expect(graphFeatureOfRef(bubble)).toMatchObject({ registrationId: 'g1', target: 'grch38_chr3', position: 1100, revisions: REV });
    expect(compareSubject(st, bubble, false)).toMatchObject({ kind: 'graph-insertion' });
    expect(compareSubject(st, { ...bubble, end: 1400 }, false)).toMatchObject({ kind: 'graph-refused' });
    expect(compareSubject(st, { kind: 'var-snp', id: 's', source: 'x' } as never, false).kind).toBe('snp');
    expect(compareSubject(st, undefined, false).kind).toBe('none');
    expect(compareSubject(st, ins, true).kind).toBe('graph-open');
    expect(compareSubject({ ...st, subject: 'variant' }, ins, true).kind).toBe('variant');
    expect(compareSubject({ ...st, dismissed: ins.id }, ins, false).kind).toBe('none');
  });

  it('per-dataset aliases from the Find row, the deletion part, the request body', () => {
    const aliases = aliasesOfRow({ chrom: 'chrSV', start: 14000, end: 14000, variantKey: 'k', aliases: [
      { source: 'sv', dataset: 'ds2', t: 'I', ref: 14003, len: 398 }, { source: 'diff', dataset: 'lift', id: 'd1', alt_bp: 300 }, { source: 'graph', dataset: null }] });
    expect(aliases).toEqual([{ dataset: 'ds2', sv: { t: 'I', ref: 14003, len: 398 } },
      { dataset: 'lift', target: { target_id: 'd1', revision: 1, target_type: 'geometry', chrom: 'chrSV', ref_start: 14000, ref_end: 14000, alt_bp: 300 } }]);
    const ref = { kind: 'sv' as const, chrom: 'chrSV', dataset_id: 'ds1', id: 'I:14000:400', sv: { t: 'I' as const, ref: 14000, len: 400 } };
    const pool = [{ id: 'ds1', label: 'A', kind: 'native' as const }, { id: 'ds2', label: 'B', kind: 'native' as const }, { id: 'lift', label: 'L', kind: 'lifted' as const }];
    expect(compareDatasets(ref, pool, aliases)).toEqual([{ dataset_id: 'ds1' }, { dataset_id: 'ds2', sv: { t: 'I', ref: 14003, len: 398 } },
      { dataset_id: 'lift', target: aliases[1].target }]);
    const s = normalizeVariantQuantSettings({ part: 'interior', comparison: 'nope', max_carriers: 99999 });
    expect(s).toMatchObject({ part: 'interior', comparison: 'carriers-datasets', max_carriers: 5000, max_reference: 500, flank: 500, junction: 150 });
    expect(effectivePart(s, true)).toBe('junction');
    expect(effectivePart({ ...s, part: 'flanks' }, true)).toBe('flanks');
    expect(effectivePart(s, false)).toBe('interior');
    const body = variantQuantBody({ ref, datasets: [{ dataset_id: 'ds1' }], comparison: 'carriers', options: { part: 'junction' }, measures: ['layer:nuc'],
      policy: { includePutative: true, includeConflicting: false, includeAmbiguous: false, includeDuplicates: false, includeQcFail: false } });
    expect(body).toMatchObject({ ref, comparison: 'carriers', options: { part: 'junction' }, measures: ['layer:nuc'] });
  });
});

describe('Compare: the docked cards', () => {
  it('a graph insertion: the graph Quantify card docked in Variants › Compare (same test ids), never floating', async () => {
    act(() => root.render(<VariantsPanel />));
    act(() => { useBrowserStore.getState().openGraphQuant({ panelId: 'host', ref: gref, label: 'Insertion 310 bp' }); showVariantsPlace({ tab: 'compare' }); });
    await flush();
    const card = q('graph-quant-card')!;
    expect(card.dataset.docked).toBe('true');
    expect(container.contains(card)).toBe(true);
    expect(card.getAttribute('data-state')).toBe('ready');
    expect(q('graph-quant-title')!.textContent).toContain('310 bp');
    for (const id of ['graph-quant-part', 'graph-quant-comparison', 'graph-quant-options-toggle', 'graph-quant-measure-graph:opening', 'graph-quant-action-split', 'graph-quant-cells'])
      expect(q(id), id).not.toBeNull();
    act(() => q('graph-quant-options-toggle')!.click());
    expect(q('graph-quant-opt-native_window')).not.toBeNull();
    expect(q('variants-compare-handoffs')).not.toBeNull();
    // A tab switch and back keeps the answer (no second request).
    act(() => showVariantsPlace({ tab: 'find' }));
    act(() => showVariantsPlace({ tab: 'compare' }));
    await flush();
    expect(fetchGraphQuant).toHaveBeenCalledTimes(1);
    expect(q('graph-quant-card')!.getAttribute('data-state')).toBe('ready');
    // Close: the card goes; nothing floats.
    act(() => q('graph-quant-close')!.click());
    expect(useBrowserStore.getState().graphQuant.open).toBeNull();
    expect(q('graph-quant-card')).toBeNull();
  });

  it('the classic layout keeps the 3.2.0 floating card (portalled to the page)', async () => {
    setVariantsClassic(true, false);
    act(() => { useBrowserStore.getState().openGraphQuant({ panelId: 'host', ref: gref, label: 'Insertion' }); });
    act(() => root.render(<GraphQuantCard />));
    await flush();
    const card = q('graph-quant-card')!;
    expect(card.dataset.docked).toBeUndefined();
    expect(container.contains(card)).toBe(false);
    expect(card.className).toContain('fixed');
  });

  it('a saved graphQuant (V2 hand-off) opens in Compare once', async () => {
    act(() => updateVariantsState({ tab: 'compare', compare: { graph: { panelId: 'host', ref: gref, label: 'Saved insertion' } } }));
    act(() => root.render(<VariantsPanel />));
    await flush();
    expect(useBrowserStore.getState().graphQuant.open?.label).toBe('Saved insertion');
    expect(variantsPanel()?.variants?.compare).toMatchObject({ subject: 'graph' });
    expect(q('graph-quant-card')?.dataset.docked).toBe('true');
  });

  it('a native SV: its carriers vs non-carriers on the same body (/api/variants/quantify), a deletion at its junction', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(q('variants-compare')!.dataset.subject).toBe('variant');
    const card = q('variant-quant-card')!;
    expect(card.dataset.docked).toBe('true');
    expect(card.getAttribute('data-state')).toBe('ready');
    expect(JSON.parse(q('variant-quant-cells')!.dataset.cells!).length).toBeGreaterThan(0);
    expect(calls[0]).toMatchObject({ ref: { kind: 'sv', sv: { t: 'I', ref: 14000, len: 400 } }, comparison: 'carriers-datasets',
      options: { part: 'interior', junction: 150, max_carriers: 500 } });
    expect(calls[0].datasets.map((d: { dataset_id: string }) => d.dataset_id)).toEqual(['ds1', 'ds2']);
    const parts = [...(q('variant-quant-part') as HTMLSelectElement).options].map(o => o.value);
    expect(parts).toEqual(['interior', 'site', 'junction', 'flanks']);
    // Genotype groups need selected variants: the option says why.
    const geno = [...(q('variant-quant-comparison') as HTMLSelectElement).options].find(o => o.value === 'genotype-datasets')!;
    expect(geno.disabled).toBe(true);
    // A deletion: junction or flanks only, with the note; the request asks for the junction.
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'D', ref: 10000, len: 1503 }, 'ds1', 'chrSV') }));
    await flush();
    expect([...(q('variant-quant-part') as HTMLSelectElement).options].map(o => o.value)).toEqual(['junction', 'flanks']);
    expect(q('variant-quant-deletion-note')).not.toBeNull();
    expect(calls.at(-1)).toMatchObject({ ref: { sv: { t: 'D', end: 11503 } }, options: { part: 'junction' } });
    // Close: Compare shows nothing for it.
    act(() => q('variant-quant-close')!.click());
    expect(q('variants-compare')!.dataset.subject).toBe('none');
  });

  it('G3 #13: the displayed reads (Keep only) are sent in a carriers comparison and a change asks again', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    act(() => useBrowserStore.setState({ filteredReadIds: { ds1: new Set(['r1']) } } as never));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(calls.at(-1)).toMatchObject({ comparison: 'carriers-datasets', read_ids: { ds1: ['r1'] } });
    expect(calls.at(-1)!.read_ids.ds2).toBeUndefined();
    act(() => useBrowserStore.setState({ filteredReadIds: { ds1: new Set(['r2']) } } as never));
    await flush();
    expect(calls.at(-1)).toMatchObject({ read_ids: { ds1: ['r2'] } });
  });

  it('G3 #11: a genotype comparison that cannot run asks nothing (never another comparison); HP needs no selected variants', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    act(() => updateVariantsState({ compare: { settings: { comparison: 'genotype-datasets' } } }));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent).toMatch(/Select variants/);
    expect(calls).toHaveLength(0);
    // HP grouping: no selected variants needed, but HP-tagged reads (as Genotype: G5 #17): none scanned, said why.
    act(() => updateVariantsState({ genotype: { source: 'hp', requireAll: false, minFraction: 0.02, labelH1H2: false } }));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent).toMatch(/HP-tagged reads/);
    expect(calls).toHaveLength(0);
    // ds1's scan holds HP-tagged reads: the request goes as asked, with no refs, for the tagged dataset only.
    const { useVariantsStore } = await import('../variantsState');
    const { scan } = await import('../variantsTestData');
    act(() => useVariantsStore.getState().putScan(scan([], { dataset_id: 'ds1', scan_key: 'hp1', hp: { tagged: 12, values: { '1': 6, '2': 6 }, untagged: 3 } })));
    act(() => updateVariantsState({ genotype: { source: 'hp', requireAll: false, minFraction: 0.03, labelH1H2: false } }));
    await flush();
    expect(q('variant-quant-genotype-why')).toBeNull();
    expect(calls.at(-1)).toMatchObject({ comparison: 'genotype-datasets', genotype: { source: 'hp', refs: [], datasets: ['ds1'] } });
  });

  it('G4 #13: HP needs a native dataset (only lifted ones compared: nothing asked); a FiberHMM layer dataset is native', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    useBrowserStore.setState({ datasets: [{ id: 'ds1', label: 'A', path: '/x.bam', data_type: 'bam_livelift' }, { id: 'ds2', label: 'B', path: '/y.bam', data_type: 'bam_livelift' }] } as never);
    act(() => updateVariantsState({ compare: { settings: { comparison: 'genotype-datasets' } },
      genotype: { source: 'hp', requireAll: false, minFraction: 0.02, labelH1H2: false } }));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent).toMatch(/aligned BAM/);
    expect(calls.filter(c => c.comparison === 'genotype-datasets')).toHaveLength(0);
    // a FiberHMM variant-layers dataset is native (Find pools it so; the engine reads it so)
    act(() => useBrowserStore.setState({ datasets: [{ id: 'ds1', label: 'A', path: '/x.bed', data_type: 'bigbed', layer_type: 'var' },
      { id: 'ds2', label: 'B', path: '/y.bam', data_type: 'bam_livelift' }] } as never));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent ?? '').not.toMatch(/aligned BAM/);
  });

  it('G4 #13: a selected SV outside the view Genotype reads it in is not compared (says why)', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    useBrowserStore.setState({ selectedFeatures: [svFeatureRef({ t: 'I', ref: 90000, len: 400 }, 'ds1', 'chrSV')] } as never);
    act(() => updateVariantsState({ compare: { settings: { comparison: 'genotype-datasets' } },
      genotype: { source: 'selected', requireAll: false, minFraction: 0.02, labelH1H2: false } }));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent).toMatch(/outside the view/);
    expect(calls.filter(c => c.comparison === 'genotype-datasets')).toHaveLength(0);
  });

  it('G4 #13: Genotype\'s source rules: haplotypes need a lifted dataset (none compared here: nothing asked)', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    act(() => updateVariantsState({ compare: { settings: { comparison: 'genotype-datasets' } },
      genotype: { source: 'haplotype', requireAll: false, minFraction: 0.02, labelH1H2: false } }));
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV') }));
    await flush();
    expect(q('variant-quant-genotype-why')?.textContent).toMatch(/lifted dataset/);
    expect(calls).toHaveLength(0);
  });

  it('without a focus, the first selected SV (the Find footer\'s Compare ›); a spent hand-off keeps a closed card closed', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) }) as unknown as Response));
    useBrowserStore.setState({ selectedFeatures: [svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV')] } as never);
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: undefined }));
    await flush();
    expect(q('variants-compare')!.dataset.subject).toBe('variant');
    // The card restored by the session and the V2 hand-off both there: the hand-off is spent; closing stays closed.
    act(() => { useBrowserStore.getState().openGraphQuant({ panelId: 'host', ref: gref, label: 'Restored' });
      updateVariantsState({ compare: { graph: { panelId: 'host', ref: gref, label: 'Restored' } } }); });
    await flush();
    expect(variantsPanel()?.variants?.compare?.graph).toBeUndefined();
    act(() => q('graph-quant-close')!.click());
    act(() => showVariantsPlace({ tab: 'find' }));
    act(() => showVariantsPlace({ tab: 'compare' }));
    await flush();
    expect(useBrowserStore.getState().graphQuant.open).toBeNull();
    expect(q('graph-quant-card')).toBeNull();
  });

  it('a graph deletion or replacement is refused with the reason', () => {
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: { ...graphSelectionRef(SEL)!, end: 1400 } }));
    expect(q('variants-compare-refusal')!.textContent).toContain(GRAPH_REFUSAL);
    expect(q('graph-quant-card')).toBeNull();
    expect(q('variant-quant-card')).toBeNull();
  });
});

describe('Compare: the ways in and out', () => {
  it('Quantify this insertion… opens Variants › Compare docked on it (the classic layout keeps the floating card)', async () => {
    useBrowserStore.setState(s => ({ panels: s.panels.filter(p => p.contentType !== 'variants') }) as never);
    setGraphQuantRouter(routeToVariantsCompare);
    act(() => openGraphQuantFor({ ...(SEL as object), alleles: [{ bp: 310 }] } as never, 'host'));
    const vp = variantsPanel();
    expect(vp?.variants).toMatchObject({ tab: 'compare', compare: { subject: 'graph' }, focus: { kind: 'graph-bubble' } });
    expect(useBrowserStore.getState().graphQuant.open?.ref.position).toBe(1100);
    // Classic: no routing.
    useBrowserStore.setState(s => ({ panels: s.panels.filter(p => p.contentType !== 'variants'), graphQuant: { ...s.graphQuant, open: null } }) as never);
    setVariantsClassic(true, false);
    act(() => openGraphQuantFor(SEL, 'host'));
    expect(variantsPanel()).toBeUndefined();
    expect(useBrowserStore.getState().graphQuant.open).not.toBeNull();
  });

  it('hand-offs: Hub › Quantify by the selection, Differential between two datasets, Associate (M1) with the set as A', () => {
    const ins = svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV');
    expect(withHubHit(ins).hubHit).toMatchObject({ setId: 'browser:sv', hitId: 'sv:chrSV:I:14000:400', stateSpec: { kind: 'sv', t: 'I', length: 400 } });
    handOffQuantify(ins);
    expect(useBrowserStore.getState().windowQuant.spec.comparison).toBe('selection');
    expect(useBrowserStore.getState().selectedFeatures.map(f => f.id)).toEqual([ins.id]);
    expect(useBrowserStore.getState().selectedFeatures[0].hubHit?.stateSpec).toBeTruthy();
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('quantify');
    const pool2 = [{ id: 'ds1', label: 'A', kind: 'native' as const }, { id: 'ds2', label: 'B', kind: 'native' as const }];
    expect(handOffDifferential([...pool2, { id: 'ds3', label: 'C', kind: 'native' as const }], ins)).toMatch(/two datasets/);
    handOffDifferential(pool2, ins);
    expect(useBrowserStore.getState().hubCompare.diff?.diff).toMatchObject({ features: 'hub-selection', sideA: ['ds1'], sideB: ['ds2'] });
    handOffAssociate(ins);
    expect(usePendingAssocSeed.getState().seed).toEqual({ aKey: 'browser:sv', mode: 'M1' });
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('assoc');
  });
});

describe('Compare: the saved aliases belong to the compared variant (Codex r2 HIGH 5)', () => {
  // Find rows of two insertions, each seen in both datasets (each dataset's own SV cluster: its alias).
  const svRow = (ref: number, len: number, jitter: number) => ({
    variantKey: `chrSV|ins|${ref}|${len}`, kind: 'ins' as const, chrom: 'chrSV', start: ref, end: ref, length: len, matched: true, seen_as: ['sv' as const],
    aliases: [{ source: 'sv' as const, id: `I:${ref}:${len}`, dataset: 'ds1', datasetId: 'ds1', t: 'I', ref, len, end: ref },
      { source: 'sv' as const, id: `I:${ref + jitter}:${len - 2}`, dataset: 'ds2', datasetId: 'ds2', t: 'I', ref: ref + jitter, len: len - 2, end: ref + jitter }],
    findKinds: ['svs' as const, 'insertions' as const],
    cells: { ds1: { sv: { carriers: 3, n: 9 } }, ds2: { sv: { carriers: 2, n: 8 } } } as never,
  });
  const pool = [{ id: 'ds1', label: 'A', kind: 'native' as const }, { id: 'ds2', label: 'B', kind: 'native' as const }];

  it('comparing A, then inspecting B and opening Compare measures B in every dataset, never A under B\'s label', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    const { compareRow } = await import('../findActions');
    act(() => root.render(<VariantsPanel />));
    act(() => compareRow(svRow(1000, 100, 3) as never, pool));
    await flush();
    // A's own aliases: ds2 measures its own cluster of A.
    expect(calls.at(-1)!.ref.sv).toMatchObject({ t: 'I', ref: 1000, len: 100 });
    expect(calls.at(-1)!.datasets).toEqual([{ dataset_id: 'ds1', sv: { t: 'I', ref: 1000, len: 100, end: 1000 } },
      { dataset_id: 'ds2', sv: { t: 'I', ref: 1003, len: 98, end: 1003 } }]);
    // Inspect another insertion (any way in: Find's click, a hub link, Python's set_variants_tab), then Compare.
    act(() => showVariantsPlace({ tab: 'inspect' }, { focus: svFeatureRef({ t: 'I', ref: 2000, len: 200 }, 'ds1', 'chrSV') }));
    act(() => showVariantsPlace({ tab: 'compare' }));
    await flush();
    const last = calls.at(-1)!;
    expect(last.ref.sv).toMatchObject({ t: 'I', ref: 2000, len: 200 });
    // No dataset keeps A's alias: each is asked about B (the ref's own cluster where it has none of its own).
    expect(JSON.stringify(last.datasets)).not.toContain('1000');
    expect(JSON.stringify(last.datasets)).not.toContain('1003');
    expect(last.datasets).toEqual([{ dataset_id: 'ds1' }, { dataset_id: 'ds2' }]);
    // Back to A by its Compare ›: its aliases again.
    act(() => compareRow(svRow(1000, 100, 3) as never, pool));
    await flush();
    const vs = variantsPanel()!.variants!;
    expect(compareAliases(compareState(vs.compare), vs.focus)[1]).toEqual({ dataset: 'ds2', sv: { t: 'I', ref: 1003, len: 98, end: 1003 } });
  });

  it('aliases saved without their variant (an older session) are not used for any focus', () => {
    const a = svFeatureRef({ t: 'I', ref: 2000, len: 200 }, 'ds1', 'chrSV');
    const st = compareState({ aliases: [{ dataset: 'ds2', sv: { t: 'I', ref: 1003, len: 98 } }] });
    expect(compareAliases(st, a)).toEqual([]);
    const bound = compareState({ aliases: [{ dataset: 'ds2', sv: { t: 'I', ref: 2001, len: 199 } }], aliasesFor: compareAliasIdentity(a) });
    expect(compareAliases(bound, a)).toEqual([{ dataset: 'ds2', sv: { t: 'I', ref: 2001, len: 199 } }]);
    expect(compareAliases(bound, svFeatureRef({ t: 'I', ref: 1000, len: 100 }, 'ds1', 'chrSV'))).toEqual([]);
    expect(compareAliases(bound, undefined)).toEqual([]);
    // The same position and length on another chromosome or in another dataset is another variant.
    expect(compareAliases(bound, svFeatureRef({ t: 'I', ref: 2000, len: 200 }, 'ds1', 'chrOther'))).toEqual([]);
    expect(compareAliases(bound, svFeatureRef({ t: 'I', ref: 2000, len: 200 }, 'ds2', 'chrSV'))).toEqual([]);
  });
});

describe('Compare: one effective policy, Find\'s (Codex r2 HIGH 7)', () => {
  it('Compare sends effectiveEvidencePolicy (the read track\'s Show duplicates / QC-fail decide those reads), as Find and Python do', async () => {
    const calls: Array<Record<string, any>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(JSON.parse(String(init.body)));
      return { ok: true, status: 200, text: async () => JSON.stringify(variantAnswer()) } as Response;
    }));
    useBrowserStore.setState({ showDuplicateReads: false, showQcFailReads: true } as never);
    act(() => root.render(<VariantsPanel />));
    act(() => showVariantsPlace({ tab: 'compare' }, { focus: svFeatureRef({ t: 'I', ref: 14000, len: 400 }, 'ds1', 'chrSV'),
      policy: { includePutative: false, includeConflicting: false, includeAmbiguous: false, includeDuplicates: true, includeQcFail: false } }));
    await flush();
    expect(calls.at(-1)!.policy).toEqual(effectiveEvidencePolicy(
      { includePutative: false, includeConflicting: false, includeAmbiguous: false, includeDuplicates: true, includeQcFail: false },
      { showDuplicateReads: false, showQcFailReads: true }));
    expect(calls.at(-1)!.policy).toMatchObject({ includePutative: false, includeDuplicates: false, includeQcFail: true });
  });
});

describe('Codex audit 63 D-19: Compare sends (and is keyed by) the conflict rules and hidden reads', () => {
  it("the body names the compared datasets' hidden reads and the conflict rules as they are now", async () => {
    const { variantQuantBody } = await import('./compareModel');
    const { useReadActionsStore } = await import('../../../stores/readActionsStore');
    const { useBrowserStore } = await import('../../../stores/browserStore');
    useBrowserStore.setState({ panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', subTracks: [] }, { id: 'pZ', contentType: 'dataset', datasetId: 'Z', subTracks: [] }] as never,
      svConflictOptions: { enabled: true } as never });
    useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r2', 'r1']), Z: new Set(['z']) } } as never);
    const q = { ref: { kind: 'sv', chrom: 'chr1', id: 'I:1:100' }, datasets: [{ dataset_id: 'A' }], comparison: 'carriers-datasets', options: {}, measures: [], policy: {} } as never;
    const body = variantQuantBody(q);
    expect(body.hidden_reads).toEqual({ A: ['r1', 'r2'] });
    expect(body.conflict_options).toEqual({ enabled: true });
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    expect(variantQuantBody(q)).not.toHaveProperty('hidden_reads');
  });
});

describe('Codex audit 63 G3 #8: a Find graph insertion keeps its feature id into Compare', () => {
  it('the alias id (and a hub carrier rule feature) becomes the graph ref id', async () => {
    const { graphFeatureOfRef } = await import('./compareModel');
    const rev = { graph: 'g1' };
    const byAlias = graphFeatureOfRef({ kind: 'graph-bubble', source: 'browser:variants-find', id: 'x', chrom: 'chr1', start: 100,
      aliases: [{ source: 'graph', registration_id: 'R', revisions: rev, target: 'T', id: 'ins:T:100-101:abc' }] } as never);
    expect(byAlias).toMatchObject({ registrationId: 'R', id: 'ins:T:100-101:abc' });
    const byHit = graphFeatureOfRef({ kind: 'graph-bubble', source: 'browser:variants-find', id: 'x', chrom: 'chr1', start: 100,
      hubHit: { stateSpec: { carriers: { registration_id: 'R', revisions: rev, target: 'T', feature: 'ins:T:100-101:def' } } } } as never);
    expect(byHit?.id).toBe('ins:T:100-101:def');
  });
});
