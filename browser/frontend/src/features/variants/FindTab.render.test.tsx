/**
 * Variants › Find as one pooled table (3.2.1 V3) from a fixture `/api/variants/find` response: a column per dataset,
 * cells not computed say so, Δ / q through the hub's findDeltaQ (the Differential engine's request), kind chips, tick
 * (the one selection) vs click (the focus, Inspect), and the selection footer.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../plugins/builtinPanels';
import { useBrowserStore } from '../../stores/browserStore';
import { fetchJson } from '../../api/sharedFetch';
import { clearFindDeltaQCache } from '../hub/findDeltaQ';
import { useWorkspaceStore } from '../plots/workspace';
import { scanSnps, svLinkage } from './api';
import { VariantsPanel } from './VariantsPanel';
import { findResponse, findSnpRow, findSvRow, scan, snp } from './variantsTestData';
import { updateVariantsState, useVariantsStore } from './variantsState';
import { aliasesOfRow, compareAliases, compareState } from './compare/compareModel';
import { setVariantsClassic } from './variantsClassicFlag';
import { clearPoolScans } from './useVariantFind';
import { forgetPanelMemory } from '../panelMemory';

vi.mock('./api', async importOriginal => ({
  ...(await importOriginal<typeof import('./api')>()),
  scanSnps: vi.fn(), svLinkage: vi.fn(), groupByAlleles: vi.fn(() => new Promise(() => {})), svsInView: vi.fn(() => new Promise(() => {})),
}));
vi.mock('../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/sharedFetch')>()),
  fetchJson: vi.fn(),
}));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const DS = [{ id: 'a', label: 'Sample A' }, { id: 'b', label: 'Sample B' }];
const SNP = snp(8000, { id: '8000:snv:C/T', ref: 'C', alleles: ['C', 'T'], alt: 'T' });
const SNP_ROW = findSnpRow(SNP, DS, { a: { carriers: 27, n: 58 } });   // b: not scanned
const INS = findSvRow({ t: 'I', ref: 9500, len: 296 }, DS, { a: { carriers: 21, n: 41 }, b: { carriers: 1, n: 33 } });
const DEL = findSvRow({ t: 'D', ref: 7600, len: 1200 }, DS, { a: { carriers: 50, n: 52 }, b: { carriers: 44, n: 47 } });
const FIND = findResponse(DS, [SNP_ROW, DEL, INS]);

let container: HTMLDivElement;
let root: Root;
let differential: any[] = [];

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  clearFindDeltaQCache();
  clearPoolScans();
  forgetPanelMemory('variants');
  differential = [];
  vi.mocked(scanSnps).mockReset();
  vi.mocked(scanSnps).mockResolvedValue(scan([SNP], { dataset_id: 'a' }));
  vi.mocked(fetchJson).mockReset();
  vi.mocked(fetchJson).mockImplementation(((url: string, init?: RequestInit) => {
    if (url.startsWith('/api/variants/find')) return Promise.resolve(FIND);
    if (url.startsWith('/api/plots/differential')) {
      const body = JSON.parse(String(init?.body));
      differential.push(body);
      return Promise.resolve({ rows: body.features.map((f: any) => ({ key: f.key, delta: f.key === INS.variantKey ? -0.49 : 0.03, deltaLo: null, deltaHi: null,
        q: f.key === INS.variantKey ? 0.0004 : 0.8, fracA: 0, fracB: 0, nA: 30, nB: 30, testable: true, reason: null })) });
    }
    return new Promise(() => {});
  }) as never);
  useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
  useWorkspaceStore.setState({ view: 'browser' } as never);
  useBrowserStore.setState({
    chrom: 'chrSNP', start: 7000, end: 11000, showDuplicateReads: false, _historyStack: [], _historyPointer: -1, selectedFeatures: [],
    datasets: [{ id: 'a', label: 'Sample A', path: '/a.bam', data_type: 'bam' }, { id: 'b', label: 'Sample B', path: '/b.bam', data_type: 'bam' }],
    panels: [
      { id: 'pa', contentType: 'dataset', datasetId: 'a', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'pb', contentType: 'dataset', datasetId: 'b', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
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
});

const q = (id: string) => container.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
const qa = (sel: string) => [...container.querySelectorAll(sel)] as HTMLElement[];
const variants = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants')?.variants;
const row = (key: string) => container.querySelector(`[data-find-row="${key}"]`) as HTMLElement;
const cell = (key: string, ds: string) => row(key).querySelector(`[data-testid="variants-find-cell"][data-dataset="${ds}"]`) as HTMLElement;

async function open() {
  act(() => root.render(<VariantsPanel />));
  await wait(700);   // the find request (debounced) and the scans
  await wait(50);
}

describe('Find: one pooled table', () => {
  it('one row per variant, a column per dataset; a cell not computed says so', async () => {
    await open();
    const find = vi.mocked(fetchJson).mock.calls.find(c => String(c[0]).startsWith('/api/variants/find'))!;
    expect(JSON.parse(String((find[1] as RequestInit).body))).toMatchObject({ chrom: 'chrSNP', start: 7000, end: 11000, datasets: ['a', 'b'],
      policy: { includePutative: true }, snp_params: { min_maf: 0.1, include_duplicates: false }, snp_failing: false });
    expect(q('variants-scope')?.textContent).toBe('Pooled: Sample A, Sample B · this view chrSNP:7,001–11,000');
    expect(qa('[data-testid="variants-find-column"]').map(c => c.dataset.dataset)).toEqual(['a', 'b']);
    expect(qa('[data-find-row]').map(r => [r.dataset.testid, r.querySelector('[data-testid$="-name"]')?.textContent])).toEqual([
      ['variants-row', 'SNP C/T'], ['variants-sv', 'DEL 1.2 kb'], ['variants-sv', 'INS +296 bp']]);
    expect(row(INS.variantKey).dataset.sv).toBe('I:9500:296');
    expect(row(SNP_ROW.variantKey).dataset.snp).toBe('8000:snv:C/T');
    expect(cell(INS.variantKey, 'a').textContent).toBe('0.51n=41');
    expect(cell(SNP_ROW.variantKey, 'a').dataset.source).toBe('snp');
    expect(cell(SNP_ROW.variantKey, 'b').textContent).toBe('not scanned');
    expect(cell(SNP_ROW.variantKey, 'b').title).toMatch(/Not computed/);
    // Seen as badges.
    expect([...row(INS.variantKey).querySelectorAll('[data-testid="variants-find-seen"]')].map(b => b.textContent)).toEqual(['SV']);
    // The other datasets' SNP scans run too (the merge reads cached scans only).
    // (b may be scanned again: the fixture's Find keeps calling it not scanned, D-18)
    expect([...new Set(vi.mocked(scanSnps).mock.calls.map(c => c[0].datasetId))].sort()).toEqual(['a', 'b']);
  });

  it('Find and the pool scans read each dataset\'s displayed reads; an empty Keep only stays empty (G4 #5)', async () => {
    useBrowserStore.setState({ filteredReadIds: { b: new Set<string>() } } as never);
    await open();
    const finds = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find'));
    expect(JSON.parse(String((finds.at(-1)![1] as RequestInit).body)).read_ids).toEqual({ b: [] });
    const forB = vi.mocked(scanSnps).mock.calls.filter(c => c[0].datasetId === 'b');
    expect(forB.length).toBeGreaterThan(0);
    expect(forB.every(c => Array.isArray(c[0].readIds) && c[0].readIds.length === 0)).toBe(true);
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('merge audit 63 Codex 321 r3 #11 / r4 #1 #2 #6: with Spanning on, a dataset shown on another view is left out and said', async () => {
    useBrowserStore.setState(s => ({ spanningOnly: true,
      panels: s.panels.map(p => (p.id === 'pb' ? { ...p, viewportOverride: { chrom: 'chrSNP', start: 8000, end: 9000 } } : p)) }) as never);
    await open();
    const finds = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find'));
    const body = JSON.parse(String((finds.at(-1)![1] as RequestInit).body));
    expect(body.datasets).toEqual(['a']);          // its counts, scans, Δ / q and linkage: one population per row
    expect(body.views).toBeUndefined();
    expect(vi.mocked(scanSnps).mock.calls.every(c => JSON.stringify(c).indexOf('"b"') < 0)).toBe(true);
    expect(q('variants-find-other-view')?.textContent).toContain('Sample B');
    useBrowserStore.setState({ spanningOnly: false } as never);
    await wait(700);
    const again = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find'));
    expect(JSON.parse(String((again.at(-1)![1] as RequestInit).body)).datasets).toEqual(['a', 'b']);   // Spanning off: pooled
  });

  it('G7 #5: a pooled panel on another chromosome keeps its empty Keep only in Find', async () => {
    useBrowserStore.setState(s => ({ filteredReadIds: { b: new Set<string>() },
      panels: s.panels.map(p => (p.id === 'pb' ? { ...p, viewportOverride: { chrom: 'chr2', start: 100, end: 900 } } : p)) }) as never);
    await open();
    const finds = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find'));
    expect(JSON.parse(String((finds.at(-1)![1] as RequestInit).body)).read_ids).toEqual({ b: [] });
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('a dataset Find keeps calling not scanned is scanned again once, then said (G4 #12: evicting scans never loop)', async () => {
    const gone = JSON.parse(JSON.stringify(FIND));
    for (const d of gone.datasets) if (d.dataset_id === 'b') d.sources.snp = { ...(d.sources.snp ?? {}), status: 'not_scanned' };
    const base = vi.mocked(fetchJson).getMockImplementation()!;
    vi.mocked(fetchJson).mockImplementation(((url: string, init?: RequestInit) =>
      url.startsWith('/api/variants/find') ? Promise.resolve(JSON.parse(JSON.stringify(gone))) : base(url, init)) as never);
    await open();
    for (let i = 0; i < 6; i++) await wait(300);
    const forB = vi.mocked(scanSnps).mock.calls.filter(c => c[0].datasetId === 'b').length;
    expect(forB).toBeGreaterThanOrEqual(1);
    expect(forB).toBeLessThanOrEqual(2);
    expect(q('variants-find-cache-miss')?.textContent).toMatch(/Sample B: the server let this scan go again/);
  });

  it('G6 #1: a lifted dataset\'s Keep only goes with Find (its counts read that subset)', async () => {
    useBrowserStore.setState(s => ({ datasets: s.datasets.map(d => (d.id === 'b' ? { ...d, data_type: 'bam_livelift' } : d)),
      filteredReadIds: { b: new Set(['q1']) } }) as never);
    await open();
    const call = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find')).at(-1)!;
    expect(JSON.parse(String((call[1] as RequestInit).body)).read_ids?.b).toEqual(['q1']);
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('G5 #16: hiding a read of b is a new scan identity: b is tried again, the cache-miss note cleared', async () => {
    const gone = JSON.parse(JSON.stringify(FIND));
    for (const d of gone.datasets) if (d.dataset_id === 'b') d.sources.snp = { ...(d.sources.snp ?? {}), status: 'not_scanned' };
    const base = vi.mocked(fetchJson).getMockImplementation()!;
    vi.mocked(fetchJson).mockImplementation(((url: string, init?: RequestInit) =>
      url.startsWith('/api/variants/find') ? Promise.resolve(JSON.parse(JSON.stringify(gone))) : base(url, init)) as never);
    await open();
    for (let i = 0; i < 6; i++) await wait(300);
    expect(q('variants-find-cache-miss')).not.toBeNull();
    const before = vi.mocked(scanSnps).mock.calls.filter(c => c[0].datasetId === 'b').length;
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const was = useReadActionsStore.getState().excludedReadIds;
    act(() => useReadActionsStore.setState({ excludedReadIds: { b: new Set(['rb1']) } } as never));
    for (let i = 0; i < 6; i++) await wait(300);
    expect(vi.mocked(scanSnps).mock.calls.filter(c => c[0].datasetId === 'b').length).toBeGreaterThan(before);
    useReadActionsStore.setState({ excludedReadIds: was } as never);
  });

  it('G7 #16: Hide read during a manual scan cancels it and leaves the status idle, not Scanning', async () => {
    const { useSnpScan } = await import('./useSnpScan');
    vi.mocked(scanSnps).mockImplementation(((_t: unknown, _p: unknown, _d: unknown, signal?: AbortSignal) => new Promise((_r, rej) => {
      signal?.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), { name: 'AbortError' })));
    })) as never);
    let api: { status: { kind: string }; scanNow: () => void } | null = null;
    const Probe = () => { api = useSnpScan({ datasetId: 'a', params: { min_maf: 0.1, min_depth: 10, both_strands: true, min_bq: 20, min_mapq: 0, mode: 'auto' } as never, autoScan: false, active: true }); return null; };
    act(() => root.render(<Probe />));
    await act(async () => { api!.scanNow(); await wait(10); });
    expect(api!.status.kind).toBe('scanning');
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const was = useReadActionsStore.getState().excludedReadIds;
    await act(async () => { useReadActionsStore.setState({ excludedReadIds: { a: new Set(['r9']) } } as never); await wait(10); });
    expect(api!.status.kind).toBe('idle');
    useReadActionsStore.setState({ excludedReadIds: was } as never);
  });

  it('G9 #6 / #10: the primary scan reads a selected expanded Carriers\' reads; an SV-only bigBed primary is never SNP-scanned', async () => {
    const { useSnpScan } = await import('./useSnpScan');
    const { useSplitPanelStore } = await import('../../stores/splitPanelStore');
    vi.mocked(scanSnps).mockImplementation((() => new Promise(() => {})) as never);
    const was = useBrowserStore.getState();
    const base = { contentType: 'dataset', subTracks: [{ type: 'reads', visible: true }], linkGroup: null, layoutRow: 0 };
    const subset = (label: string, key: string) => ({ groupId: 'split-1', label, colour: '#000', count: 2, sourcePanelId: 'src', rule: { kind: 'frozen', datasetId: 'ins', groupKeys: [key] } });
    useSplitPanelStore.setState({ reads: { 'ins:split-1:0': { ids: new Set(['c1', 'c2']), state: 'ready' }, 'ins:split-1:1': { ids: new Set(['r1']), state: 'ready' } } } as never);
    useBrowserStore.setState({ chrom: 'chrT', start: 0, end: 2000, selectedDatasets: new Set(['c']),
      datasets: [{ id: 'ins', label: 'ins', data_type: 'bam', paths: [] }, { id: 'alt1', label: 'alt', data_type: 'bam', paths: [] },
        { id: 'z', label: 'Z', data_type: 'bigbed', layer_type: 'sv' }],
      panels: [{ ...base, id: 'src', datasetId: 'ins', collapsed: true, collapsedBySplitGroup: 'split-1' },
        { ...base, id: 'c', datasetId: 'alt1', collapsed: false, stateKey: 'c~alt', ownLocus: true, viewportOverride: { chrom: 'chrT_INS', start: 0, end: 3000 },
          readSubset: subset('Carriers', '0'), altAllele: { cluster: { datasetId: 'ins' }, restore: { stateKey: 'ins:split-1:0' } } },
        { ...base, id: 'r', datasetId: 'ins', collapsed: false, stateKey: 'ins:split-1:1', readSubset: subset('Reference', '1') },
        { ...base, id: 'pz', datasetId: 'z', collapsed: false }] } as never);
    const params = { min_maf: 0.1, min_depth: 10, both_strands: true, min_bq: 20, min_mapq: 0, mode: 'auto' } as never;
    let api: { scanNow: () => void } | null = null;
    let ds = 'ins';
    const Probe = () => { api = useSnpScan({ datasetId: ds, params, autoScan: false, active: true }); return null; };
    act(() => root.render(<Probe />));
    await act(async () => { api!.scanNow(); await wait(10); });
    expect(vi.mocked(scanSnps).mock.calls.at(-1)![0]).toMatchObject({ datasetId: 'ins', readIds: ['c1', 'c2'] });
    const n = vi.mocked(scanSnps).mock.calls.length;
    ds = 'z';
    act(() => root.render(<Probe />));
    await act(async () => { api!.scanNow(); await wait(10); });
    expect(vi.mocked(scanSnps).mock.calls.length).toBe(n);
    useSplitPanelStore.setState({ reads: {} } as never);
    useBrowserStore.setState({ selectedDatasets: new Set(), datasets: was.datasets, panels: was.panels, chrom: was.chrom, start: was.start, end: was.end } as never);
  });

  it('G8 #12: an SV-only bigBed is never SNP-scanned (not a failure); a failure names its dataset', async () => {
    const { usePoolSnpScans } = await import('./useVariantFind');
    const scanBase = vi.mocked(scanSnps).getMockImplementation()!;
    vi.mocked(scanSnps).mockImplementation(((t: { datasetId: string }, ...rest: unknown[]) =>
      t.datasetId === 'x' ? Promise.reject(new Error('boom')) : (scanBase as (...a: unknown[]) => unknown)(t, ...rest)) as never);
    const was = useBrowserStore.getState().datasets;
    useBrowserStore.setState({ datasets: [...was, { id: 'z', label: 'Z', data_type: 'bigbed', layer_type: 'sv' }] } as never);
    let api: { rescan: (ids: string[], onStart?: (id: string) => void) => void; error: string | null } | null = null;
    const Probe = () => {
      api = usePoolSnpScans({ pool: [{ id: 'x', label: 'X', kind: 'native', colour: null }, { id: 'z', label: 'Z', kind: 'native', colour: null }] as never,
        primary: '', region: { chrom: 'chr1', start: 0, end: 1000 } as never, params: {} as never, duplicates: false, qcfail: false,
        identity: 'i8', auto: false, active: false }) as never;
      return null;
    };
    act(() => root.render(<Probe />));
    const started: string[] = [];
    await act(async () => { api!.rescan(['x', 'z'], id => { started.push(id); }); await wait(50); });
    expect(started).toEqual(['x']);
    expect(api!.error).toBe('X: boom');
    useBrowserStore.setState({ datasets: was } as never);
    vi.mocked(scanSnps).mockImplementation(scanBase as never);
  });

  it('G5 #16 / G7 #17: a rescan counts each dataset\'s attempt when its scan starts; one failing never stops the next', async () => {
    const { usePoolSnpScans } = await import('./useVariantFind');
    const scanBase = vi.mocked(scanSnps).getMockImplementation()!;
    vi.mocked(scanSnps).mockImplementation(((t: { datasetId: string }, ...rest: unknown[]) =>
      t.datasetId === 'x' ? Promise.reject(new Error('boom')) : (scanBase as (...a: unknown[]) => unknown)(t, ...rest)) as never);
    let api: { rescan: (ids: string[], onStart?: (id: string) => void) => void } | null = null;
    const Probe = () => {
      api = usePoolSnpScans({ pool: [{ id: 'x', label: 'X', kind: 'native', colour: null }, { id: 'y', label: 'Y', kind: 'native', colour: null }] as never,
        primary: '', region: { chrom: 'chr1', start: 0, end: 1000 } as never, params: {} as never, duplicates: false, qcfail: false,
        identity: 'i', auto: false, active: false });
      return null;
    };
    act(() => root.render(<Probe />));
    const started: string[] = [];
    await act(async () => { api!.rescan(['x', 'y'], id => { started.push(id); }); await wait(50); });
    // (x failing never stops y: each dataset is scanned, G7 #17)
    expect(started).toEqual(['x', 'y']);
    // a retry naming y alone scans y alone: uncached x, which failed, never comes first again (G6 #14)
    started.length = 0;
    await act(async () => { api!.rescan(['y'], id => { started.push(id); }); await wait(50); });
    expect(started).toEqual(['y']);
    vi.mocked(scanSnps).mockImplementation(scanBase as never);
  });

  it('Δ and q against the first dataset through the hub\'s findDeltaQ (the Differential engine), for rows counted in both', async () => {
    await open();
    await wait(800);
    expect(differential).toHaveLength(1);
    const body = differential[0];
    expect(body.groups).toMatchObject({ A: { datasets: ['b'] }, B: { datasets: ['a'] } });
    // The SNP row is counted in one dataset only: not asked.
    expect(body.features.map((f: any) => f.key)).toEqual([DEL.variantKey, INS.variantKey]);
    expect(body.features[1].refs[0]).toMatchObject({ source: 'browser:variants-find', hub_hit: { stateSpec: { kind: 'sv', t: 'I', length: 296 }, datasets: ['a', 'b'] } });
    const dq = row(INS.variantKey).querySelector('[data-testid="find-delta-q"]') as HTMLElement;
    expect(dq.textContent).toBe('−49 pp q <0.001');
    expect(q('find-delta-q-head')?.textContent).toContain('Sample B vs Sample A');
    const snpDq = row(SNP_ROW.variantKey).querySelector('[data-testid="find-delta-q"]') as HTMLElement;
    expect(snpDq.textContent).toBe('—');
    expect(snpDq.title).toMatch(/one dataset only/);
    // The per-read states behind Δ / q follow Evidence ▸ (V5): the ref carries the policy, and the note says so.
    expect(body.features[1].refs[0].hub_hit.stateSpec.policy).toMatchObject({ includePutative: true, includeConflicting: false });
    const note = q('variants-find-note')!.textContent!;
    expect(note).not.toMatch(/does not change them/);
    expect(note).toMatch(/Δ and q: .*follow Evidence ▸/);
  });

  it('kind chips with counts filter the rows; Insertions keeps the lens list test id', async () => {
    await open();
    expect(qa('[data-variants-kind]').map(c => c.textContent)).toEqual(['All3', 'SNPs1', 'Indels0', 'SVs2', 'Insertions1']);
    act(() => (container.querySelector('[data-variants-kind="svs"]') as HTMLElement).click());
    expect(variants()?.findKind).toBe('svs');
    expect(qa('[data-find-row]')).toHaveLength(2);
    expect(q('variants-svs')).not.toBeNull();
    act(() => (container.querySelector('[data-variants-kind="insertions"]') as HTMLElement).click());
    expect(q('insertion-lens-list')?.querySelectorAll('[data-find-row]')).toHaveLength(1);
  });

  it('tick = select (the one selection); click = the focus, at Inspect', async () => {
    await open();
    act(() => (row(DEL.variantKey).querySelector('[data-testid="variants-sv-select"]') as HTMLInputElement).click());
    expect(useBrowserStore.getState().selectedFeatures).toMatchObject([{ kind: 'sv', datasetId: 'a', id: 'D:7600:1200', variantKey: DEL.variantKey }]);
    expect(variants()?.tab ?? 'find').toBe('find');   // a tick never leaves Find
    act(() => (row(SNP_ROW.variantKey).querySelector('[data-testid="variants-find-select"]') as HTMLInputElement).click());
    expect(variants()?.selected).toEqual(['8000:snv:C/T']);
    expect(useBrowserStore.getState().selectedFeatures.map(f => f.kind)).toEqual(['sv', 'var-snp']);
    expect(row(SNP_ROW.variantKey).dataset.selected).toBe('true');
    // Untick: out of both selections.
    act(() => (row(SNP_ROW.variantKey).querySelector('[data-testid="variants-find-select"]') as HTMLInputElement).click());
    expect(variants()?.selected).toEqual([]);
    expect(useBrowserStore.getState().selectedFeatures.map(f => f.kind)).toEqual(['sv']);
    // Click a row: the focus, at Inspect (a deletion: Evidence).
    act(() => row(DEL.variantKey).querySelector('td:nth-child(2)')!.dispatchEvent(new MouseEvent('click', { bubbles: true })));
    expect(variants()).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' }, focus: { kind: 'sv', id: 'D:7600:1200', label: 'DEL 1.2 kb' } });
    expect(useBrowserStore.getState().selectedFeatures).toHaveLength(1);   // a click never changes the selection
  });

  it('the footer: N selected → Genotype › · Compare › · Show in Hub', async () => {
    await open();
    expect(q('variants-selected')?.textContent).toBe('None selected');
    expect((q('variants-to-genotype') as HTMLButtonElement).disabled).toBe(true);
    act(() => (row(INS.variantKey).querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    act(() => (row(SNP_ROW.variantKey).querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    expect(q('variants-selected')?.textContent).toBe('2 selected');
    expect(qa('[data-testid="variants-find-chip"]').map(c => c.textContent?.replace('×', ''))).toEqual(['INS 296', 'SNP C/T']);
    act(() => q('variants-to-hub')!.click());
    expect(useWorkspaceStore.getState().view).toBe('hub');
    act(() => q('variants-to-genotype')!.click());
    expect(variants()).toMatchObject({ tab: 'genotype', combo: { source: 'selected' } });
  });

  it('the footer\'s Compare › compares the selection, not an older focus (Codex r2 MED)', async () => {
    await open();
    // Inspect A (a click: the focus), back to Find, tick B, Compare ›.
    act(() => row(DEL.variantKey).querySelector('td:nth-child(2)')!.dispatchEvent(new MouseEvent('click', { bubbles: true })));
    expect(variants()?.focus).toMatchObject({ variantKey: DEL.variantKey });
    act(() => updateVariantsState({ tab: 'find' }));
    await wait(750);
    act(() => (row(INS.variantKey).querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    act(() => q('variants-to-compare')!.click());
    const v = variants()!;
    expect(v.tab).toBe('compare');
    expect(v.focus).toMatchObject({ kind: 'sv', variantKey: INS.variantKey });
    // With B's own per-dataset aliases, bound to B.
    expect(compareAliases(compareState(v.compare), v.focus)).toEqual(aliasesOfRow(INS));
    // A focus that is itself selected stays the compared one.
    act(() => updateVariantsState({ tab: 'find' }));
    await wait(750);
    act(() => (row(DEL.variantKey).querySelector('[data-testid="variants-sv-select"]') as HTMLInputElement).click());
    act(() => q('variants-to-compare')!.click());
    expect(variants()?.focus).toMatchObject({ variantKey: INS.variantKey });    // Only a SNP ticked: Compare says what a SNP is compared by, never an older focus.
    act(() => updateVariantsState({ tab: 'find' }));
    await wait(750);
    act(() => (row(INS.variantKey).querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    act(() => (row(DEL.variantKey).querySelector('[data-testid="variants-sv-select"]') as HTMLInputElement).click());
    expect(useBrowserStore.getState().selectedFeatures).toEqual([]);
    act(() => (row(SNP_ROW.variantKey).querySelector('input[type="checkbox"]') as HTMLInputElement).click());
    act(() => q('variants-to-compare')!.click());
    expect(variants()?.focus).toMatchObject({ kind: 'var-snp' });
  });

  it('the row menu: Go to, Copy, Genotype ›, Compare ›; an SV row\'s lens, Inspect difference and SNP alleles', async () => {
    await open();
    act(() => (row(INS.variantKey).querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
    const items = [...document.querySelectorAll('[data-testid="variants-find-menu"] [role="menuitem"]')].map(e => e.textContent);
    expect(items).toEqual(['Go to', 'Copy', 'Group in this panel', 'Split into panels…', 'Genotype ›', 'Compare ›', 'Inspect reads', 'Inspect difference', 'SNP alleles']);
    act(() => (document.querySelector('[data-testid="variants-find-goto"]') as HTMLElement).click());
    const st = useBrowserStore.getState();
    expect([st.chrom, Math.round(st.end - st.start), Math.round((st.start + st.end) / 2)]).toEqual(['chrSNP', 2000, 9501]);
    act(() => (row(INS.variantKey).querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
    act(() => (document.querySelector('[data-testid="variants-find-compare"]') as HTMLElement).click());
    expect(variants()).toMatchObject({ tab: 'compare', focus: { variantKey: INS.variantKey } });
  });
});

describe('Find linkage follows the displayed reads (audit 63 original scope)', () => {
  it('a filter change clears the linkage shown and drops an answer asked under the old reads', async () => {
    const LINK = { counts: { carriers: 21, reference: 20 }, linked: 0, tested: 0, snps: [] };
    vi.mocked(svLinkage).mockResolvedValue(LINK as never);
    await open();
    const ask = () => {
      act(() => (row(INS.variantKey).querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
      act(() => (document.querySelector('[data-testid="variants-sv-linkage"]') as HTMLElement).click());
    };
    ask();
    await wait(20);
    expect(q('variants-sv-linkage-result')).not.toBeNull();
    act(() => useBrowserStore.setState({ minFootprints: 9 } as never));
    await wait(20);
    expect(q('variants-sv-linkage-result')).toBeNull();
    // an answer asked before a change, arriving after it: dropped
    let late!: (v: unknown) => void;
    vi.mocked(svLinkage).mockReturnValue(new Promise(r => { late = r; }) as never);
    ask();
    act(() => useBrowserStore.setState({ minFootprints: 3 } as never));
    await act(async () => { late(LINK); });
    await wait(20);
    expect(q('variants-sv-linkage-result')).toBeNull();
  });

  it('G5 #20: linkage reads the row\'s cohort (Find\'s window, the displayed subset); a SNP filter change clears it', async () => {
    const LINK = { counts: { carriers: 21, reference: 20 }, linked: 0, tested: 0, snps: [] };
    vi.mocked(svLinkage).mockResolvedValue(LINK as never);
    useBrowserStore.setState({ filteredReadIds: { a: new Set(['r1', 'r2']) } } as never);
    await open();
    act(() => (row(INS.variantKey).querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
    act(() => (document.querySelector('[data-testid="variants-sv-linkage"]') as HTMLElement).click());
    await wait(20);
    const target = vi.mocked(svLinkage).mock.calls.at(-1)![0];
    expect(target).toMatchObject({ datasetId: 'a', chrom: 'chrSNP', start: 7000, end: 11000, readIds: ['r1', 'r2'] });
    expect(q('variants-sv-linkage-result')).not.toBeNull();
    act(() => updateVariantsState({ params: { min_maf: 0.1, min_depth: 33, both_strands: true, min_bq: 20, min_mapq: 0, mode: 'auto' } } as never));
    await wait(20);
    expect(q('variants-sv-linkage-result')).toBeNull();
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it("G5 #20: linkage reads Find's window, not the alias dataset's own panel view", async () => {
    vi.mocked(svLinkage).mockResolvedValue({ counts: { carriers: 1, reference: 1 }, linked: 0, tested: 0, snps: [] } as never);
    // Find is scoped on b, whose panel shows its own window; the INS row's alias is a's (the pool's first)
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.id === 'pb' ? { ...p, viewportOverride: { chrom: 'chrSNP', start: 7500, end: 10500 } }
      : p.id === 'panel-variants' ? { ...p, variants: { ...(p.variants ?? {}), datasetId: 'b' } } : p)) } as never));
    await open();
    act(() => (row(INS.variantKey).querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
    act(() => (document.querySelector('[data-testid="variants-sv-linkage"]') as HTMLElement).click());
    await wait(20);
    expect(vi.mocked(svLinkage).mock.calls.at(-1)![0]).toMatchObject({ datasetId: 'a', chrom: 'chrSNP', start: 7500, end: 10500 });
  });
});
