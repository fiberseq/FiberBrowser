/**
 * Variants › Inspect (3.2.1, V4): routing (each entry → focus + view), the docked inspectors (Evidence on a lifted
 * dataset; one body, no floating copy), the classic layout's floating host, Graph's empty states (no package, previews
 * off) and the paths of a graph insertion, and the model (Find row matching, carrier requests, zygosity, path rows).
 */
import '../../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../../plugins/builtinPanels';
import { useBrowserStore } from '../../../stores/browserStore';
import { resetPreviewsForTests } from '../../../utils/previewFeatures';
import { fetchJson } from '../../../api/sharedFetch';
import { getDifferenceReads } from '../../liveLift/api';
import { useDifferenceSelection, restoreDifferenceSelection, type DifferenceSelection } from '../../differences/selectionStore';
import { selectNativeDifference } from '../../differences/selection';
import { DifferenceInspectorRoot } from '../../differences/DifferenceInspector';
import { selectGraph } from '../../graphPanel/selectionStore';
import { useGraphStatusStore } from '../../graphPanel/statusStore';
import { fetchCarriers } from '../../graphPanel/carriers/api';
import type { GraphSelection } from '../../graphPanel/inspection';
import { VariantsPanel } from '../VariantsPanel';
import { setVariantsClassic } from '../variantsClassicFlag';
import { openVariantsHitLink } from '../variantsOpeners';
import { showVariantsPlace, updateVariantsState } from '../variantsState';
import type { FindRow } from '../variantIdentity';
import { snpOfFocus } from './SnpFocus';
import { carrierRequests, carrierLine, describeFocus, matchFindRow, pathRows, sameAsText, zygosityOf } from './inspectModel';

vi.mock('../../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../../api/sharedFetch')>()),
  fetchJson: vi.fn(),
}));
vi.mock('../../liveLift/api', async importOriginal => ({ ...(await importOriginal<typeof import('../../liveLift/api')>()), getDifferences: vi.fn(() => new Promise(() => {})), getDifferenceReads: vi.fn() }));
vi.mock('../../graphPanel/carriers/api', async importOriginal => ({ ...(await importOriginal<typeof import('../../graphPanel/carriers/api')>()), fetchCarriers: vi.fn() }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const REVS = { package: 'p1', graph: 'g1', db: 'd1', maps: 'm1' };
const GRAPH_SET = `browser:graph:demo-graph:${JSON.stringify(REVS)}:ref_chrT`;
const GRAPH_SELECTION = { schema: 1, kind: 'graph-difference', what: 'insertion', panelId: 'panel-graph-view', registrationId: 'demo-graph',
  revisions: REVS, targetBinding: 'ref_chrT', targetReference: null, contig: 'chrT', target: { start: 600, end: 600 }, locusKey: 'g12',
  selectedAllele: null, alleles: [{ id: 'a1', paths: ['hap1_chrT'], bp: 310, status: 'ok', inverted: false, source: [] }], base: null, unavailable: [],
  occurrence: null, complete: true, provenance: 'direct', canonical: null, reads: null } as unknown as GraphSelection;
const LIFTED = { id: 'lifted', label: 'Sample A · lifted', path: '/l.bam', data_type: 'bam_livelift',
  live_lift: { key: 'key-1', manifest: 'map.json', map_label: 'map', settings: {}, haplotypes: ['h1', 'h2'], haplotype_labels: { h1: 'hap1', h2: 'hap2' } } };
const NATIVE = { id: 'aligned', label: 'Sample A · aligned', path: '/a.bam', data_type: 'bam' };
const DIFF = { id: 'd7', hap: 'h1', hap_label: 'hap1', kind: 'insertion', reason: 'source_insertion', source: 'assembly', t_start: 600, t_end: 600,
  ref_bp: 0, alt_bp: 310, chain: 1, strand: '+', src: { contig: 'src', start: 100, end: 410 }, grch38: '', alt: null } as DifferenceSelection['difference'];
const liftSelection = (inspect?: boolean): DifferenceSelection => ({ datasetId: 'lifted', panelId: 'p-lift', viewKey: 'k', chrom: 'chrT', difference: DIFF,
  ...(inspect === undefined ? {} : { inspect }) });

let container: HTMLDivElement;
let root: Root;
const variantsPanel = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants');
const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

function routeFetch(find: unknown = { rows: [], graph: { status: 'no_graph', message: 'no graph package is registered' } }) {
  vi.mocked(fetchJson).mockImplementation(((url: string) => {
    if (url.includes('/api/variants/find')) return Promise.resolve(find);
    if (url.includes('/api/variants/carriers')) return Promise.reject(new Error('API error 409: not counted here'));
    return new Promise(() => {});
  }) as never);
}

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  resetPreviewsForTests(true);
  routeFetch();
  vi.mocked(getDifferenceReads).mockResolvedValue({ dataset_id: 'lifted', lift_key: 'key-1', chrom: 'chrT', pos: 600, end: 600, rows: [], summary: {}, capped: false, max_records: 500 } as never);
  useDifferenceSelection.getState().select(null);
  useBrowserStore.setState({ graphSelection: null, graphInspect: false } as never);
  useGraphStatusStore.setState({ status: { helper: { available: true, source: 'bundled' }, registrations: [], registration_errors: [], limits: { target_bp: 50000, paths: 64, context_bp: 0 } } as never, error: null, refused: false });
  useBrowserStore.setState({
    chrom: 'chrT', start: 0, end: 2000, _historyStack: [], _historyPointer: -1, selectedFeatures: [], showDuplicateReads: false,
    datasets: [NATIVE, LIFTED] as never,
    panels: [
      { id: 'p-native', contentType: 'dataset', datasetId: 'aligned', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'p-lift', contentType: 'dataset', datasetId: 'lifted', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 1 },
    ],
  } as never);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  setVariantsClassic(false, false);
  useDifferenceSelection.getState().select(null);
});

describe('routing: every inspect opens Variants docked at the matching view, with the variant as the focus', () => {
  it('an inspected lift difference (⌘-click, right-click › Inspect, a map gap) → Inspect › Evidence; a plain click does not route', () => {
    act(() => useDifferenceSelection.getState().select(liftSelection(false)));
    expect(variantsPanel()).toBeUndefined();
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' },
      focus: { kind: 'var-diff', id: 'd7', source: 'browser:diff:lifted', datasetId: 'lifted' } });
  });

  it('an SV inspected on a native BAM (the SV row\'s ⌘-click, Find\'s Inspect difference) → Evidence, focus = the SV row\'s ref', () => {
    act(() => selectNativeDifference({ id: 'c1', t: 'I', ref: 600, len: 300, end: 600 }, 'aligned', 'chrT'));
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' }, focus: { kind: 'sv', id: 'I:600:300', datasetId: 'aligned' } });
  });

  it('G6 #13 / G7 #1: SNP Inspect\'s linked SVs read the panel\'s displayed reads now (Keep only made after the scan)', async () => {
    const { useVariantsStore } = await import('../variantsState');
    const { scan: mkScan, snp: mkSnp } = await import('../variantsTestData');
    // (an unrestricted scan; the panel's Keep only applied after it)
    const target = { datasetId: 'aligned', chrom: 'chrT', start: 0, end: 2000 };
    useBrowserStore.setState({ filteredReadIds: { aligned: new Set(['k1']) } } as never);
    const sc = { ...mkScan([mkSnp(500, { id: '500:snv:A/G' })], { dataset_id: 'aligned', scan_key: 'g6-13', region: { chrom: 'chrT', start: 0, end: 2000 } }), target };
    useVariantsStore.setState({ scans: { 'g6-13': sc }, latest: { 'aligned|aligned': 'g6-13', aligned: 'g6-13' }, scanning: {}, hovered: null } as never);
    useBrowserStore.setState(st => ({ panels: [...st.panels, { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] }) as never);
    act(() => root.render(<VariantsPanel />));
    const snpRef = { kind: 'var-snp', source: 'browser:snp:aligned:g6-13', id: 'snp:aligned:chrT:500:snv:A/G', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus: snpRef as never }));
    await wait(30);
    // (the panel then moves elsewhere: linkage stays at the SNP's own scan locus, G8 #2)
    useBrowserStore.setState(st => ({ panels: st.panels.map(p => (p.datasetId === 'aligned' ? { ...p, viewportOverride: { chrom: 'chrT', start: 5000, end: 9000 } } : p)) }) as never);
    act(() => (q('variants-snp-find-linked') as HTMLElement).click());
    await wait(30);
    const call = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/svs')).at(-1);
    expect(JSON.parse(String((call![1] as RequestInit).body)).read_ids).toEqual(['k1']);
    expect(JSON.parse(String((call![1] as RequestInit).body))).toMatchObject({ chrom: 'chrT', start: 0, end: 2000 });
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('G7 #2: a restored SNP focus with no scan on the page refetches it with the panel\'s Keep only', async () => {
    const { useVariantsStore } = await import('../variantsState');
    useBrowserStore.setState({ filteredReadIds: { aligned: new Set<string>() } } as never);
    useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null } as never);
    useBrowserStore.setState(st => ({ panels: [...st.panels, { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] }) as never);
    act(() => root.render(<VariantsPanel />));
    const snpRef = { kind: 'var-snp', source: 'browser:snp:aligned:gone', id: 'snp:aligned:chrT:500:snv:A/G', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus: snpRef as never }));
    await wait(40);
    const call = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/snps')).at(-1);
    expect(JSON.parse(String((call![1] as RequestInit).body)).read_ids).toEqual([]);
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('G8 #5: with Spanning on, a restored SNP is read again at the panel\'s view (the bounds its reads span); a read filter refetches; away from the view: said', async () => {
    const { useVariantsStore } = await import('../variantsState');
    useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null } as never);
    useBrowserStore.setState(st => ({ spanningOnly: true, showQcFailReads: false,
      panels: [...st.panels, { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] }) as never);
    act(() => root.render(<VariantsPanel />));
    const snpRef = { kind: 'var-snp', source: 'browser:snp:aligned:gone', id: 'snp:aligned:chrT:500:snv:A/G', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus: snpRef as never }));
    await wait(40);
    const snps = () => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/snps'));
    // (the panel shows chrT:0-2000: not the SNP's ±1 kb search window, 0-1501)
    expect(JSON.parse(String((snps().at(-1)![1] as RequestInit).body))).toMatchObject({ chrom: 'chrT', start: 0, end: 2000 });
    const n = snps().length;
    act(() => useBrowserStore.setState({ showQcFailReads: true } as never));
    await wait(40);
    expect(snps().length).toBe(n + 1);
    // the panel moves away from the SNP: its displayed reads there are not defined, and no scan is asked
    act(() => useBrowserStore.setState(st => ({ panels: st.panels.map(p => (p.datasetId === 'aligned' ? { ...p, viewportOverride: { chrom: 'chrT', start: 5000, end: 9000 } } : p)) }) as never));
    await wait(40);
    expect(snps().length).toBe(n + 1);
    expect(q('variants-snp-focus')?.textContent).toContain('Spanning is on');
    useBrowserStore.setState({ spanningOnly: false, showQcFailReads: false } as never);
  });

  it('G8 #4: a linkage check asked under other read settings is dropped (pending: no further request; completed: cleared)', async () => {
    const { useVariantsStore } = await import('../variantsState');
    const { scan: mkScan, snp: mkSnp } = await import('../variantsTestData');
    const target = { datasetId: 'aligned', chrom: 'chrT', start: 0, end: 2000 };
    const sc = { ...mkScan([mkSnp(500, { id: '500:snv:A/G' })], { dataset_id: 'aligned', scan_key: 'g8-4', region: { chrom: 'chrT', start: 0, end: 2000 } }), target };
    useVariantsStore.setState({ scans: { 'g8-4': sc }, latest: { 'aligned|aligned': 'g8-4', aligned: 'g8-4' }, scanning: {}, hovered: null } as never);
    let release: (v: unknown) => void = () => {};
    vi.mocked(fetchJson).mockImplementation(((url: string) => {
      if (url.includes('/api/variants/svs')) return new Promise(r => { release = r; });
      if (url.includes('/api/variants/sv_linkage')) return Promise.resolve({ tested: 1, linked: 1, snps: [{ id: '500:snv:A/G', pos: 500, alleles: ['A', 'G'],
        carriers: { n: 4, minor: 4, fraction: 1 }, reference: { n: 4, minor: 0, fraction: 0 }, diff: 1, linked: true }] });
      return new Promise(() => {});
    }) as never);
    const cluster = { id: 'c1', t: 'I', ref: 600, len: 300, end: 600, support: 4 };
    useBrowserStore.setState(st => ({ showQcFailReads: false,
      panels: [...st.panels, { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] }) as never);
    act(() => root.render(<VariantsPanel />));
    const snpRef = { kind: 'var-snp', source: 'browser:snp:aligned:g8-4', id: 'snp:aligned:chrT:500:snv:A/G', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus: snpRef as never }));
    await wait(30);
    const linkage = () => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/sv_linkage')).length;
    // pending: QC-fail reads turned on while the SVs in view are on their way
    act(() => (q('variants-snp-find-linked') as HTMLElement).click());
    await wait(10);
    act(() => useBrowserStore.setState({ showQcFailReads: true } as never));
    await act(async () => { release({ clusters: [cluster], n_reads: 8, min_len: 50 }); await new Promise(r => setTimeout(r, 30)); });
    expect(linkage()).toBe(0);
    expect(document.querySelectorAll('[data-testid="variants-snp-linked-sv"]').length).toBe(0);
    // completed: shown, then cleared when a read setting changes
    act(() => (q('variants-snp-find-linked') as HTMLElement).click());
    await wait(10);
    await act(async () => { release({ clusters: [cluster], n_reads: 8, min_len: 50 }); await new Promise(r => setTimeout(r, 30)); });
    expect(document.querySelectorAll('[data-testid="variants-snp-linked-sv"]').length).toBe(1);
    act(() => useBrowserStore.setState({ showQcFailReads: false } as never));
    await wait(20);
    expect(document.querySelectorAll('[data-testid="variants-snp-linked-sv"]').length).toBe(0);
    expect(q('variants-snp-select-both')).toBeNull();
  });

  it('G9 #1 / #11: with Spanning on, linkage reads at the panel\'s view (away from it: said); an SNP no linkage tested is not a negative', async () => {
    const { useVariantsStore } = await import('../variantsState');
    const { scan: mkScan, snp: mkSnp } = await import('../variantsTestData');
    const target = { datasetId: 'aligned', chrom: 'chrT', start: 0, end: 2000 };
    const sc = { ...mkScan([mkSnp(500, { id: '500:snv:A/G' })], { dataset_id: 'aligned', scan_key: 'g9-1', region: { chrom: 'chrT', start: 0, end: 2000 } }), target };
    useVariantsStore.setState({ scans: { 'g9-1': sc }, latest: { 'aligned|aligned': 'g9-1', aligned: 'g9-1' }, scanning: {}, hovered: null } as never);
    vi.mocked(fetchJson).mockImplementation(((url: string) => {
      if (url.includes('/api/variants/svs')) return Promise.resolve({ clusters: [{ id: 'c1', t: 'I', ref: 600, len: 300, end: 600, support: 4 }], n_reads: 8, min_len: 50 });
      if (url.includes('/api/variants/sv_linkage')) return Promise.resolve({ tested: 0, linked: 0, snps: [] });
      return new Promise(() => {});
    }) as never);
    useBrowserStore.setState(st => ({ spanningOnly: true,
      panels: [...st.panels.map(p => (p.datasetId === 'aligned' ? { ...p, viewportOverride: { chrom: 'chrT', start: 0, end: 3000 } } : p)),
        { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }] }) as never);
    act(() => root.render(<VariantsPanel />));
    const snpRef = { kind: 'var-snp', source: 'browser:snp:aligned:g9-1', id: 'snp:aligned:chrT:500:snv:A/G', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus: snpRef as never }));
    await wait(30);
    act(() => (q('variants-snp-find-linked') as HTMLElement).click());
    await wait(30);
    const svs = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/svs'));
    // (the panel widened to 0-3000 after the scan of 0-2000: Spanning is judged where the reads are shown)
    expect(JSON.parse(String((svs.at(-1)![1] as RequestInit).body))).toMatchObject({ chrom: 'chrT', start: 0, end: 3000 });
    expect(q('variants-snp-linked')?.textContent).toContain('not tested');
    expect(q('variants-snp-linked')?.textContent).not.toContain('No SV in view is linked');
    act(() => useBrowserStore.setState(st => ({ panels: st.panels.map(p => (p.datasetId === 'aligned' ? { ...p, viewportOverride: { chrom: 'chrT', start: 5000, end: 9000 } } : p)) }) as never));
    await wait(20);
    const n = svs.length;
    act(() => (q('variants-snp-find-linked') as HTMLElement).click());
    await wait(30);
    expect(vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/svs')).length).toBe(n);
    expect(q('variants-snp-linked')?.textContent).toContain('Spanning is on');
    useBrowserStore.setState({ spanningOnly: false } as never);
  });

  it('G6 #1: Inspect\'s Find lookup sends each pooled dataset\'s hidden reads', async () => {
    const { useReadActionsStore } = await import('../../../stores/readActionsStore');
    const was = useReadActionsStore.getState().excludedReadIds;
    useReadActionsStore.setState({ excludedReadIds: { aligned: new Set(['h1']) } } as never);
    act(() => root.render(<VariantsPanel />));
    act(() => selectNativeDifference({ id: 'c1', t: 'I', ref: 600, len: 300, end: 600 }, 'aligned', 'chrT'));
    await wait(60);
    const call = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).includes('/api/variants/find')).at(-1);
    expect(JSON.parse(String((call![1] as RequestInit).body)).hidden_reads).toEqual({ aligned: ['h1'] });
    useReadActionsStore.setState({ excludedReadIds: was } as never);
  });

  it('the graph\'s Inspect (and ⌘-click) → Inspect › Graph; Reads + Graph stays when on show; a plain graph click does not route', () => {
    act(() => selectGraph(GRAPH_SELECTION, false));
    expect(variantsPanel()).toBeUndefined();
    act(() => selectGraph(GRAPH_SELECTION, true));
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'graph' }, focus: { kind: 'graph-bubble', id: `${GRAPH_SET}:g12` } });
    act(() => showVariantsPlace({ tab: 'inspect', view: 'reads+graph' }));
    act(() => selectGraph({ ...GRAPH_SELECTION, locusKey: 'g13' }, true));
    expect(variantsPanel()?.variants).toMatchObject({ inspect: { view: 'reads+graph' }, focus: { id: `${GRAPH_SET}:g13` } });
  });

  it('hub hit links: var.diff → Evidence, graph.bubble → Graph (focus kept as the hub named it)', () => {
    const diffFocus = { kind: 'var-diff', source: 'browser:diff:lifted', id: 'd7', datasetId: 'lifted', chrom: 'chrT', start: 600, end: 600, label: 'hap1 insertion' };
    expect(openVariantsHitLink({ focus: diffFocus })).toBe(true);
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' }, focus: { id: 'd7', label: 'hap1 insertion' } });
    const bubble = { kind: 'graph-bubble', source: GRAPH_SET, id: `${GRAPH_SET}:g12`, chrom: 'chrT', start: 600, end: 600 };
    expect(openVariantsHitLink({ focus: bubble })).toBe(true);
    expect(variantsPanel()?.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'graph' }, focus: { kind: 'graph-bubble', id: `${GRAPH_SET}:g12` } });
  });

  it('a restored session or undo snapshot never opens a panel; the classic layout routes nothing', () => {
    useBrowserStore.setState(s => ({ differencesSession: { ...s.differencesSession, selectionSnapshot: liftSelection(true) } }) as never);
    act(() => restoreDifferenceSelection());
    expect(useDifferenceSelection.getState().selection?.difference.id).toBe('d7');
    expect(variantsPanel()).toBeUndefined();
    act(() => setVariantsClassic(true, false));
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    act(() => selectGraph(GRAPH_SELECTION, true));
    expect(variantsPanel()).toBeUndefined();
  });
});

describe('docked inspectors', () => {
  it('Evidence on a lifted dataset: the assembly inspection docked in Variants, one body, none floating', async () => {
    act(() => root.render(<DifferenceInspectorRoot><VariantsPanel /></DifferenceInspectorRoot>));
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    await wait(30);
    const bodies = document.querySelectorAll('[data-testid="live-lift-diff-popover"]');
    expect(bodies.length).toBe(1);
    expect((bodies[0] as HTMLElement).dataset.docked).toBe('true');
    expect(bodies[0].getAttribute('role')).toBe('region');
    expect(bodies[0].closest('[data-testid="variants-inspect-evidence"]')).not.toBeNull();
    expect(bodies[0].textContent).toContain('Molecule');
    expect(q('variants-card')?.dataset.kind).toBe('ins');
    // Escape is the page's when docked: it never clears the inspected difference.
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(useDifferenceSelection.getState().selection?.difference.id).toBe('d7');
  });

  it('Evidence follows the focus: a SNP focused after an insertion never shows the insertion\'s Difference inspector', async () => {
    act(() => root.render(<DifferenceInspectorRoot><VariantsPanel /></DifferenceInspectorRoot>));
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    await wait(30);
    expect(document.querySelector('[data-testid="variants-inspect-evidence"] [data-testid="live-lift-diff-popover"]')).not.toBeNull();
    // Focus a SNP (a Find row click), Evidence still on show.
    const snp = { kind: 'var-snp', source: 'browser:snp:aligned:k', id: 'snp:aligned:chrT:500:snv:A/T', datasetId: 'aligned', chrom: 'chrT', start: 500, end: 501 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'evidence' }, { focus: snp as never }));
    await wait(30);
    const evidence = q('variants-inspect-evidence')!;
    expect(evidence.querySelector('[data-testid="live-lift-diff-popover"]')).toBeNull();
    expect(evidence.querySelector('[data-testid="difference-inspector"]')).toBeNull();
    expect(evidence.dataset.hasSelection).toBeUndefined();
    expect(q('variants-evidence-snp')?.textContent).toMatch(/allele counts by strand/);
    // Nothing floats instead.
    expect(document.querySelectorAll('[data-testid="live-lift-diff-popover"]').length).toBe(0);
    // Another SV focus whose difference is not the inspected one: its own evidence loads, never the insertion's.
    const sv = { kind: 'sv', source: 'browser:sv:aligned', id: 'D:900:120', datasetId: 'aligned', chrom: 'chrT', start: 900, end: 1020 };
    act(() => showVariantsPlace({ tab: 'inspect', view: 'evidence' }, { focus: sv as never }));
    await wait(30);
    const shownId = useDifferenceSelection.getState().selection?.difference.id;
    expect(shownId).not.toBe('d7');
    expect(q('variants-inspect-evidence')!.querySelector('[data-testid="live-lift-diff-popover"]')).toBeNull();
    // A lift difference focused by an alias of its id: its own inspector (not "Loading" for ever).
    act(() => showVariantsPlace({ tab: 'inspect', view: 'evidence' }, { focus: { kind: 'var-diff', source: 'browser:diff:lifted', id: 'd7-alias', datasetId: 'lifted', chrom: 'chrT', start: 600, end: 600 } as never }));
    act(() => useDifferenceSelection.getState().select({ ...liftSelection(true), difference: { ...DIFF, aliases: ['d7-alias'] } }));
    await wait(30);
    expect(document.querySelector('[data-testid="variants-inspect-evidence"] [data-testid="live-lift-diff-popover"]')).not.toBeNull();
    // Back on the insertion: its inspector again.
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    await wait(30);
    expect(document.querySelector('[data-testid="variants-inspect-evidence"] [data-testid="live-lift-diff-popover"]')).not.toBeNull();
  });

  it('the classic layout keeps the floating host (a dialog over the reads), and Escape closes it', async () => {
    act(() => setVariantsClassic(true, false));
    act(() => root.render(<DifferenceInspectorRoot><div /></DifferenceInspectorRoot>));
    act(() => useDifferenceSelection.getState().select(liftSelection(true)));
    await wait(30);
    const body = q('live-lift-diff-popover')!;
    expect(body.getAttribute('role')).toBe('dialog');
    expect(body.dataset.docked).toBeUndefined();
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(useDifferenceSelection.getState().selection).toBeNull();
  });

  it('the graph inspector docks in Inspect › Graph (graph-inspector, with its close)', async () => {
    useGraphStatusStore.setState({ status: { helper: { available: true }, registrations: [{ id: 'demo-graph', label: 'demo', revisions: REVS, producer: 'x', build_target: 'y',
      bindings: [{ key: 'ref_chrT', path: { sample: 'ref', haplotype: '0', contig: 'chrT' }, assembly: 'ref', reference: 'ref', size: 10000, size_inferred: false, fragments: [], uncovered: [] }], maps: [] }],
      registration_errors: [], limits: { target_bp: 50000, paths: 64, context_bp: 0 } } as never });
    vi.mocked(fetchCarriers).mockReturnValue(new Promise(() => {}));
    act(() => root.render(<DifferenceInspectorRoot><VariantsPanel /></DifferenceInspectorRoot>));
    act(() => selectGraph(GRAPH_SELECTION, true));
    await wait(20);
    const body = q('graph-inspector')!;
    expect(body.dataset.docked).toBe('true');
    expect(body.closest('[data-testid="variants-inspect-graph"]')).not.toBeNull();
    expect(document.querySelectorAll('[data-testid="graph-inspector"]').length).toBe(1);
    act(() => q('graph-inspector-close')!.click());
    expect(q('graph-inspector')).toBeNull();
  });
});

describe('Inspect › Graph', () => {
  const focusIns = { kind: 'sv', source: 'aligned', id: 'I:600:310', datasetId: 'aligned', chrom: 'chrT', start: 600, end: 601, label: 'INS 310' };

  it('no package: the plain empty state, Register a graph package… by a typed path (no file dialog)', async () => {
    const register = vi.fn(async () => null);
    useGraphStatusStore.setState({ register } as never);
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never); updateVariantsState({ tab: 'inspect', inspect: { view: 'graph' }, focus: focusIns as never }); });
    act(() => root.render(<VariantsPanel />));
    await wait(20);
    expect(q('variants-inspect-graph-empty-title')?.textContent).toBe('No graph package covers this locus');
    act(() => q('variants-graph-register')!.click());
    const input = q('variants-graph-register-path') as HTMLInputElement;
    act(() => { const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!; set.call(input, '/data/pkg'); input.dispatchEvent(new Event('input', { bubbles: true })); });
    await act(async () => { q('variants-graph-register-submit')!.click(); await Promise.resolve(); });
    expect(register).toHaveBeenCalledWith('/data/pkg');
  });

  it('previews off: Graph and Reads + Graph are hidden, and a line says why', () => {
    resetPreviewsForTests(false);
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never); updateVariantsState({ tab: 'inspect', inspect: { view: 'graph' }, focus: focusIns as never }); });
    act(() => root.render(<VariantsPanel />));
    expect(q('variants-inspect-view-graph')).toBeNull();
    expect(q('variants-inspect-view-reads+graph')).toBeNull();
    expect(q('variants-inspect-previews-off')?.textContent).toMatch(/Settings › Show preview features/);
    expect(q('variants-inspect-graph')).toBeNull();
  });

  it('a graph insertion (hub bubble): paths carried / absent with reads, Reads + Graph offered with the SV alias, the same-as line', async () => {
    useGraphStatusStore.setState({ status: { helper: { available: true }, registrations: [{ id: 'demo-graph', label: 'demo', revisions: REVS, producer: 'x', build_target: 'y', bindings: [], maps: [] }],
      registration_errors: [], limits: { target_bp: 50000, paths: 64, context_bp: 0 } } as never });
    const row: FindRow = { variantKey: 'chrT|ins|600|303-329', kind: 'ins', chrom: 'chrT', start: 600, end: 600, length: 310, matched: true, seen_as: ['sv', 'diff', 'graph'],
      aliases: [{ source: 'sv', dataset: 'aligned', datasetId: 'aligned', t: 'I', ref: 600, len: 310 }, { source: 'diff', dataset: 'lifted', datasetId: 'lifted', id: 'd7', hap: 'hap1' },
        { source: 'graph', id: 'ins:ref_chrT:599-600:abc', target: 'ref_chrT', registration_id: 'demo-graph', revisions: REVS }], findKinds: ['svs', 'insertions'], cells: {} };
    routeFetch({ rows: [row], graph: { status: 'computed' } });
    vi.mocked(fetchCarriers).mockResolvedValue({ feature: { id: 'ins:ref_chrT:599-600:abc', kind: 'insertion', target: 'ref_chrT', contig: 'chrT', lo: 599, hi: 600, position: 600, bp: 310,
      carrier_paths: ['hap1_chrT'], non_carrier_paths: ['hap2_chrT', 'ref_chrT'], zygosity: 'heterozygous',
      paths: { hap1_chrT: { status: 'carrier', interior: [100, 410], bp: 310 }, hap2_chrT: { status: 'non-carrier' }, ref_chrT: { status: 'non-carrier' } } },
      options: {}, observations: [{ dataset: 'lifted', label: 'l', kind: 'graph', binding: 'hap1_chrT', contig: 'chrT', hap: 'hap1', path_status: 'ok', counts: { carrier: 2, 'non-carrier': 1, 'not covering': 0 } }],
      reads: [{ dataset: 'lifted', id: 'r1', aid: 'r1', path: 'hap1_chrT', hap: 'hap1', status: 'carrier', evidence: null },
        { dataset: 'lifted', id: 'r2', aid: 'r2', path: 'hap1_chrT', hap: 'hap1', status: 'carrier', evidence: null },
        { dataset: 'lifted', id: 'r3', aid: 'r3', path: 'hap2_chrT', hap: 'hap2', status: 'non-carrier', evidence: null }],
      counts: { carrier: 2, 'non-carrier': 1, 'not covering': 0 }, notes: [] } as never);
    const bubble = { kind: 'graph-bubble', source: GRAPH_SET, id: `${GRAPH_SET}:g12`, chrom: 'chrT', start: 600, end: 600 };
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never); updateVariantsState({ tab: 'inspect', inspect: { view: 'graph' }, focus: bubble as never }); });
    act(() => root.render(<VariantsPanel />));
    await wait(40);
    const rows = [...document.querySelectorAll('[data-testid="variants-graph-path"]')].map(e => [(e as HTMLElement).dataset.path, (e as HTMLElement).dataset.status, e.lastElementChild?.textContent]);
    expect(rows).toEqual([['hap1_chrT', 'carried', '2'], ['hap2_chrT', 'absent', '1'], ['ref_chrT', 'absent', '—']]);
    expect(q('variants-graph-same-as')?.textContent).toMatch(/live-lift difference d7 of Sample A · lifted and SV \+310 bp of Sample A · aligned/);
    expect(q('variants-inspect-view-reads+graph')).not.toBeNull();
    expect(q('variants-card')?.dataset.seenAs).toBe('sv diff graph');
    expect(q('variants-graph-identify-allele')?.hasAttribute('disabled')).toBe(false);
    expect(q('variants-graph-show-as-graph')?.dataset.dataset).toBe('lifted');
    // Codex audit 63 G9 #3: with Spanning reads only, the Graph view's counts read the reads the façade reads
    expect(vi.mocked(fetchCarriers).mock.calls.at(-1)![1]).toEqual({});
    act(() => useBrowserStore.setState({ spanningOnly: true } as never));
    await wait(40);
    expect(vi.mocked(fetchCarriers).mock.calls.at(-1)![1]).toEqual({ spanning: true });
    useBrowserStore.setState({ spanningOnly: false } as never);
  });
});

describe('the model', () => {
  const row = (over: Partial<FindRow>): FindRow => ({ variantKey: 'chrT|ins|600|303-329', kind: 'ins', chrom: 'chrT', start: 600, end: 600, length: 310, matched: false,
    seen_as: ['sv'], aliases: [], findKinds: [], cells: {}, ...over });

  it('matches a focus to its Find row by alias, else by the identity rule', () => {
    const sv = row({ aliases: [{ source: 'sv', dataset: 'aligned', t: 'I', ref: 602, len: 312 }] });
    const other = row({ start: 900, end: 900, variantKey: 'chrT|ins|900|303-329' });
    expect(matchFindRow([other, sv], { kind: 'sv', source: 'aligned', id: 'I:600:310', datasetId: 'aligned', chrom: 'chrT', start: 600, end: 601 } as never)).toBe(sv);
    const g = row({ start: 605, end: 605, seen_as: ['graph'], aliases: [{ source: 'graph', id: 'ins:x' }] });
    expect(matchFindRow([other, g], { kind: 'graph-bubble', source: 's', id: 's:g1', chrom: 'chrT', start: 600, end: 600, variantKey: 'chrT|ins|600|303-329' } as never)).toBe(g);
  });

  it('asks one carrier request per alias, skipping the host-only sources when not allowed', () => {
    const r = row({ aliases: [{ source: 'sv', dataset: 'aligned', t: 'I', ref: 600, len: 310 }, { source: 'diff', dataset: 'lifted', id: 'd7', hap: 'hap1' },
      { source: 'graph', id: 'ins:a', registration_id: 'g', revisions: REVS }] });
    const focus = { kind: 'sv', source: 'aligned', id: 'I:600:310', datasetId: 'aligned', chrom: 'chrT', start: 600, end: 601 } as never;
    const all = carrierRequests(r, focus, { window: () => [0, 2000], graphAllowed: true, liftedAllowed: true });
    expect(all.map(x => x.source)).toEqual(['native', 'lifted', 'graph']);
    expect(all[1].body).toMatchObject({ source: 'lifted', dataset_id: 'lifted', pos: 600, end: 600, item_id: 'd7' });
    expect(all[1].body).not.toHaveProperty('lift_hap');
    expect(carrierRequests(r, focus, { window: () => [0, 2000], graphAllowed: false, liftedAllowed: false }).map(x => x.source)).toEqual(['native']);
  });

  it('reads zygosity from the graph, else from the native carrier share (parameters), and words the carriers', () => {
    const counts = (c: number, n: number) => ({ carrier: c, non_carrier: n, not_covering: 0, conflicting: 0, ambiguous: 0, other_allele: 0 });
    expect(zygosityOf([{ source: 'native', counts: counts(40, 36) } as never])).toEqual({ word: 'heterozygous', from: 'native' });
    expect(zygosityOf([{ source: 'native', counts: counts(70, 2) } as never])?.word).toBe('homozygous');
    expect(zygosityOf([{ source: 'native', counts: counts(2, 2) } as never])).toBeNull();
    expect(zygosityOf([{ source: 'native', counts: counts(70, 2) } as never, { source: 'graph', counts: counts(1, 1), variant: { zygosity: 'heterozygous' } } as never]))
      .toEqual({ word: 'heterozygous', from: 'graph' });
    expect(carrierLine('native', counts(44, 33), { confirmed: 41, putative: 3 })).toBe('41 confirmed · 3 putative · 33 reference');
    expect(carrierLine('lifted', counts(41, 37), {})).toBe('41 carriers · 37 non-carriers');
  });

  it('accepts the refs Find (V3) writes: a var.snp hit id, a lift difference or graph bubble named by its variantKey', () => {
    const scan = { dataset_id: 'ds1', region: { chrom: 'chrSNP' }, snps: [{ id: '8000:snv:T/G', pos: 8000 }, { id: '9000:snv:A/G', pos: 9000 }] } as never;
    expect(snpOfFocus({ kind: 'var-snp', source: 'browser:snp:ds1:k', id: 'snp:ds1:chrSNP:9000:snv:A/G', chrom: 'chrSNP', start: 9000, end: 9001 } as never, scan))
      .toMatchObject({ id: '9000:snv:A/G' });
    expect(snpOfFocus({ kind: 'var-snp', source: 'browser:snp:ds2:k', id: 'snp:ds2:chrSNP:9000:snv:A/G', chrom: 'chrSNP', start: 9000, end: 9001 } as never, scan)).toBeNull();
    const diff = { kind: 'var-diff', source: 'browser:find', id: 'chrT|ins|600|303-329', chrom: 'chrT', start: 600, end: 600, variantKey: 'chrT|ins|600|303-329' } as never;
    expect(describeFocus(diff)).toMatchObject({ kind: 'ins', source: 'diff', approxLength: 316 });
    expect(matchFindRow([row({ aliases: [{ source: 'diff', dataset: 'lifted', id: 'd7' }] })], diff)?.aliases[0].id).toBe('d7');
  });

  it('path rows: carried / absent / other allele / unresolved', () => {
    const rows = pathRows({ id: 'f', kind: 'insertion', target: 't', contig: 'c', lo: 1, hi: 2, position: 2, bp: 300, zygosity: 'heterozygous',
      carrier_paths: ['a'], non_carrier_paths: ['b'], paths: { a: { status: 'carrier', bp: 300 }, b: { status: 'non-carrier' }, c: { status: 'other', reason: 'allele length differs' }, d: { status: 'unavailable' } } },
      [{ path: 'a', status: 'carrier' }, { path: 'b', status: 'not covering' }]);
    expect(rows.map(r => [r.path, r.status, r.reads])).toEqual([['a', 'carried', 1], ['b', 'absent', 0], ['c', 'other allele', 0], ['d', 'unresolved', 0]]);
    expect(describeFocus({ kind: 'sv', source: 'x', id: 'D:100:50', chrom: 'c', start: 100, end: 150 } as never)).toMatchObject({ kind: 'del', length: 50, end: 150 });
    expect(sameAsText(row({ matched: false }), x => x, 'graph')).toBeNull();
  });
});
