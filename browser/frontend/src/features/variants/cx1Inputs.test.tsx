/**
 * Codex round 1 (3.2.1 Variants), Find's inputs:
 * - HIGH 6: Find and Inspect send one effective policy (the shared tiers + the read track's Show duplicates / Show
 *   QC-fail toggles) and the SV clip-conflict options;
 * - MED: a failed refresh keeps the old rows marked stale (their own request key), with the error.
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
import { scanSnps } from './api';
import { VariantsPanel } from './VariantsPanel';
import { findResponse, findSvRow, scan, snp } from './variantsTestData';
import { effectiveEvidencePolicy, updateVariantsState, useVariantsStore } from './variantsState';
import { poolDatasets } from './findModel';
import { setVariantsClassic } from './variantsClassicFlag';
import { clearPoolScans, findBody, useVariantFind, type FindRequest, type FindState } from './useVariantFind';
import { useInspectData } from './inspect/useInspectData';
import { forgetPanelMemory } from '../panelMemory';
import { DEFAULT_EVIDENCE_POLICY } from './variantIdentity';
import type { VariantRef } from './variantsState';

vi.mock('./api', async importOriginal => ({
  ...(await importOriginal<typeof import('./api')>()),
  scanSnps: vi.fn(), groupByAlleles: vi.fn(() => new Promise(() => {})), svsInView: vi.fn(() => new Promise(() => {})),
}));
vi.mock('../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/sharedFetch')>()),
  fetchJson: vi.fn(),
}));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const DS = [{ id: 'a', label: 'Sample A' }, { id: 'b', label: 'Sample B' }];
const INS = findSvRow({ t: 'I', ref: 9500, len: 296 }, DS, { a: { carriers: 21, n: 41 }, b: { carriers: 1, n: 33 } });
const FIND = findResponse(DS, [INS]);
const CONFLICT = { enabled: false, max_distance: 5000, min_mapq: 10, min_overlap: 200, min_clip_fraction: 0.4 };

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  clearFindDeltaQCache();
  clearPoolScans();
  forgetPanelMemory('variants');
  vi.mocked(scanSnps).mockReset();
  vi.mocked(scanSnps).mockResolvedValue(scan([snp(8000)], { dataset_id: 'a' }));
  vi.mocked(fetchJson).mockReset();
  vi.mocked(fetchJson).mockImplementation(((url: string) => {
    if (url.startsWith('/api/variants/find')) return Promise.resolve(FIND);
    // (Carrier requests stay pending: what they ask is the test.)
    return new Promise(() => {});
  }) as never);
  useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
  useWorkspaceStore.setState({ view: 'browser' } as never);
  useBrowserStore.setState({
    chrom: 'chrSNP', start: 7000, end: 11000, showDuplicateReads: false, showQcFailReads: false, _historyStack: [], _historyPointer: -1, selectedFeatures: [],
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

const bodies = (prefix: string) => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith(prefix))
  .map(c => JSON.parse(String((c[1] as RequestInit).body)));

describe('HIGH 6: one effective policy from the real controls, and the conflict options', () => {
  it('effectiveEvidencePolicy: the tiers are the shared policy\'s, duplicates / QC-fail the read track\'s toggles', () => {
    const shared = { ...DEFAULT_EVIDENCE_POLICY, includeAmbiguous: true };
    expect(effectiveEvidencePolicy(shared, { showDuplicateReads: true, showQcFailReads: true }))
      .toEqual({ ...shared, includeDuplicates: true, includeQcFail: true });
    // The toggles are the only control of those two fields (no box in Evidence ▸): off is off.
    expect(effectiveEvidencePolicy({ ...shared, includeDuplicates: true, includeQcFail: true }, { showDuplicateReads: false, showQcFailReads: false }))
      .toEqual({ ...shared, includeDuplicates: false, includeQcFail: false });
  });

  it('findBody sends the conflict options beside the policy (never inside it: the policy shape is frozen)', () => {
    const q: FindRequest = { region: { chrom: 'c', start: 0, end: 10 }, datasets: ['a'], policy: { ...DEFAULT_EVIDENCE_POLICY }, minLen: 50,
      params: {} as never, duplicates: false, qcfail: false, failing: false, conflictOptions: CONFLICT };
    const body = findBody(q)!;
    expect(body.conflict_options).toEqual(CONFLICT);
    expect(Object.keys(body.policy as object).sort()).toEqual(Object.keys(DEFAULT_EVIDENCE_POLICY).sort());
  });

  it('Find asks with the toggles\' duplicates / QC-fail and the conflict options', async () => {
    useBrowserStore.setState({ showDuplicateReads: true, showQcFailReads: true, svConflictOptions: CONFLICT } as never);
    act(() => root.render(<VariantsPanel />));
    await wait(800);
    const find = bodies('/api/variants/find').at(-1)!;
    expect(find.policy).toMatchObject({ includePutative: true, includeDuplicates: true, includeQcFail: true });
    expect(find.conflict_options).toEqual(CONFLICT);
    expect(find.snp_params).toMatchObject({ include_duplicates: true, include_qcfail: true });
  });

  it('Inspect\'s find and native carrier requests send the effective policy and the conflict options', async () => {
    useBrowserStore.setState({ showDuplicateReads: true, showQcFailReads: true, svConflictOptions: CONFLICT } as never);
    const focus: VariantRef = { kind: 'sv', source: 'a', id: 'I:9500:296', datasetId: 'a', chrom: 'chrSNP', start: 9500, end: 9501 } as VariantRef;
    function Probe() {
      useInspectData(focus, effectiveEvidencePolicy(DEFAULT_EVIDENCE_POLICY, useBrowserStore.getState()), true, false);
      return null;
    }
    act(() => root.render(<Probe />));
    await wait(50);
    const find = bodies('/api/variants/find').at(-1)!;
    expect(find.policy).toMatchObject({ includeDuplicates: true, includeQcFail: true });
    expect(find.conflict_options).toEqual(CONFLICT);
    const carriers = bodies('/api/variants/carriers');
    expect(carriers.length).toBeGreaterThan(0);
    for (const c of carriers) {
      expect(c.source).toBe('native');
      expect(c.policy).toMatchObject({ includeDuplicates: true, includeQcFail: true });
      expect(c.conflict_options).toEqual(CONFLICT);
    }
  });

  it('Inspect in the panel reads the read toggles too (not the stored policy\'s defaults)', async () => {
    useBrowserStore.setState({ showDuplicateReads: true, showQcFailReads: true, svConflictOptions: CONFLICT } as never);
    const focus = { kind: 'sv', source: 'a', id: 'I:9500:296', datasetId: 'a', chrom: 'chrSNP', start: 9500, end: 9501 };
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { tab: 'inspect', inspect: { view: 'evidence' }, focus } } : p)) }) as never);
    act(() => root.render(<VariantsPanel />));
    await wait(100);
    const carriers = bodies('/api/variants/carriers');
    expect(carriers.length).toBeGreaterThan(0);
    expect(carriers[0].policy).toMatchObject({ includeDuplicates: true, includeQcFail: true });
    expect(carriers[0].conflict_options).toEqual(CONFLICT);
  });
});

describe('MED: a failed refresh keeps the old rows stale', () => {
  it('the rows of the earlier request stay marked stale, with the error', async () => {
    let out: FindState | null = null;
    let fail = false;
    vi.mocked(fetchJson).mockImplementation(((url: string) => {
      if (url.startsWith('/api/variants/find')) return fail ? Promise.reject(new Error('API error 500: boom')) : Promise.resolve(FIND);
      return new Promise(() => {});
    }) as never);
    const base: FindRequest = { region: { chrom: 'chrSNP', start: 7000, end: 11000 }, datasets: ['a', 'b'], policy: { ...DEFAULT_EVIDENCE_POLICY },
      minLen: 50, params: {} as never, duplicates: false, qcfail: false, failing: false };
    function Probe({ q }: { q: FindRequest }) {
      out = useVariantFind(q, 'r0');
      return null;
    }
    act(() => root.render(<Probe q={base} />));
    await wait(500);
    expect(out!.data).toBe(FIND);
    expect(out!.stale).toBe(false);
    fail = true;
    const moved = { ...base, region: { chrom: 'chrSNP', start: 8000, end: 12000 } };
    act(() => root.render(<Probe q={moved} />));
    await wait(500);
    expect(out!.data).toBe(FIND);
    expect(out!.error).toBe('boom');
    expect(out!.stale).toBe(true);
    expect(out!.loading).toBe(false);
  });
});

describe('MED: close_panel of a retired lens name closes what open_panel opened', () => {
  it('3.2.1: closes Variants (the lens is its Inspect › Reads); classic: closes the lens panel, not Variants', async () => {
    const { applySettingsUpdate } = await import('../../hooks/jupyterStateBridge');
    const variants = { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 };
    const lens = { id: 'panel-lens', contentType: 'insertion-lens', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 };
    useBrowserStore.setState({ panels: [variants] } as never);
    applySettingsUpdate({ close_panel: 'insertion-lens' } as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual([]);
    setVariantsClassic(true, false);
    useBrowserStore.setState({ panels: [variants, lens] } as never);
    applySettingsUpdate({ close_panel: 'insertion-lens' } as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['variants']);
    // Classic with no lens open: nothing else is closed.
    applySettingsUpdate({ close_panel: 'insertion-lens' } as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['variants']);
  });
});

describe('HIGH 7: the pooled Find keeps 3.2.0\'s FiberHMM-layer and own-reference workflows', () => {
  const panel = (id: string, datasetId: string, extra: Record<string, unknown> = {}) => ({ id, contentType: 'dataset', datasetId, ...extra });
  const label = (d: { id: string }) => d.id;

  it('a bigBed dataset with FiberHMM var / sv layers is pooled as an aligned dataset; one without them is not', () => {
    const ds = [{ id: 'a', data_type: 'bam' }, { id: 'L', data_type: 'bigbed', companion_layers: { var: ['/v.bb'], sv: ['/s.bb'] } },
      { id: 'S', data_type: 'bigbed', layer_type: 'sv' }, { id: 'F', data_type: 'bigbed', companion_layers: {} }];
    const pool = poolDatasets([panel('pa', 'a'), panel('pl', 'L'), panel('ps', 'S'), panel('pf', 'F')] as never, ds as never, label);
    expect(pool.map(d => [d.id, d.kind])).toEqual([['a', 'native'], ['L', 'native'], ['S', 'native']]);
  });

  it('panels on a reference of their own pool together (the selected panel\'s reference), apart from the main genome\'s', () => {
    const ds = [{ id: 'a', data_type: 'bam' }, { id: 'b', data_type: 'bam' }, { id: 'd1', data_type: 'bam' }, { id: 'd2', data_type: 'bam' }];
    const panels = [panel('pa', 'a'), panel('pd1', 'd1', { genome: 'dm6' }), panel('pb', 'b'), panel('pd2', 'd2', { genome: 'dm6' })];
    expect(poolDatasets(panels as never, ds as never, label).map(d => d.id)).toEqual(['a', 'b']);
    expect(poolDatasets(panels as never, ds as never, label, null).map(d => d.id)).toEqual(['a', 'b']);
    expect(poolDatasets(panels as never, ds as never, label, 'dm6').map(d => d.id)).toEqual(['d1', 'd2']);
  });

  it('Find on a panel with its own reference lists its view, asked on that reference (panel_genome), and scans its pool there', async () => {
    useBrowserStore.setState({
      datasets: [{ id: 'a', label: 'Sample A', path: '/a.bam', data_type: 'bam' }, { id: 'd1', label: 'Fly 1', path: '/d1.bam', data_type: 'bam' },
        { id: 'd2', label: 'Fly 2', path: '/d2.bam', data_type: 'bam' }],
      panels: [
        { id: 'pa', contentType: 'dataset', datasetId: 'a', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
        { id: 'pd1', contentType: 'dataset', datasetId: 'd1', genome: 'dm6', viewportOverride: { chrom: 'chr2L', start: 1000, end: 5000 },
          subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: null, layoutRow: 1 },
        { id: 'pd2', contentType: 'dataset', datasetId: 'd2', genome: 'dm6', viewportOverride: { chrom: 'chr2L', start: 1000, end: 5000 },
          subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: null, layoutRow: 1 },
        { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 },
      ],
    } as any);
    updateVariantsState({ datasetId: 'd1', autoScan: true });
    act(() => root.render(<VariantsPanel />));
    await wait(900);
    const call = vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).startsWith('/api/variants/find')).at(-1);
    expect(call).toBeTruthy();
    expect(String(call![0])).toBe('/api/variants/find?panel_genome=dm6');
    const body = JSON.parse(String((call![1] as RequestInit).body));
    expect(body).toMatchObject({ chrom: 'chr2L', start: 1000, end: 5000, datasets: ['d1', 'd2'] });
    expect(container.querySelector('[data-testid="variants-scope"]')?.textContent).toContain('Pooled: Fly 1, Fly 2');
    // The other dataset of the pool is scanned on its reference too (scopedUrl's panel_genome).
    const others = vi.mocked(scanSnps).mock.calls.filter(c => c[0].datasetId === 'd2');
    expect(others.length).toBeGreaterThan(0);
    expect(others[0][0]).toMatchObject({ genome: 'dm6', chrom: 'chr2L' });
  });

  it('an SV row of a FiberHMM-layer dataset: Group / Split are offered; SNP alleles says it needs the BAM (as 3.2.0\'s SVs tab)', async () => {
    const LDS = [{ id: 'L', label: 'Layers' }];
    const DEL = findSvRow({ t: 'D', ref: 7600, len: 1200 }, LDS, { L: { carriers: 20, n: 30 } });
    vi.mocked(fetchJson).mockImplementation(((url: string) => (String(url).startsWith('/api/variants/find')
      ? Promise.resolve(findResponse(LDS, [DEL])) : new Promise(() => {}))) as never);
    useBrowserStore.setState({
      datasets: [{ id: 'L', label: 'Layers', path: '/fp.bb', data_type: 'bigbed', companion_layers: { var: ['/v.bb'], sv: ['/s.bb'] } }],
      panels: [
        { id: 'pl', contentType: 'dataset', datasetId: 'L', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
        { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 },
      ],
    } as any);
    act(() => root.render(<VariantsPanel />));
    await wait(800);
    const find = bodies('/api/variants/find').at(-1)!;
    expect(find.datasets).toEqual(['L']);
    const r = container.querySelector(`[data-find-row="${DEL.variantKey}"]`) as HTMLElement;
    act(() => (r.querySelector('[data-testid="variants-find-row-menu"]') as HTMLElement).click());
    const item = (id: string) => document.querySelector(`[data-testid="variants-find-menu"] [data-testid="${id}"]`) as HTMLButtonElement | null;
    expect(item('variants-find-group')?.disabled).toBe(false);
    expect(item('variants-find-split')?.disabled).toBe(false);
    expect(item('variants-sv-linkage')?.disabled).toBe(true);
    expect(item('variants-sv-linkage')?.title).toMatch(/need the BAM/);
  });
});
