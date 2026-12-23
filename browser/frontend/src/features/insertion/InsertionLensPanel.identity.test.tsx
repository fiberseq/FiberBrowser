import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { forgetRememberedState } from '../../hooks/useRememberedState';
import { resetPanelMemory } from '../panelMemory';
import { resetPreviewsForTests } from '../../utils/previewFeatures';
import { InsertionLensPanel } from './InsertionLensPanel';
import { setInsertionLensState } from './insertionLensTarget';
import type { InsertionLensTarget, LensResponse } from './insertionLensModel';
import { splitBySv } from '../../utils/svAlleleSplit';
import { identifyLens } from './IdentifyTab';
import { openAltAllelePanel } from '../altAllele/altAllelePanel';
import { downloadTextFile } from '../../utils/analysisExport';
import { drawReadTrack } from '../../components/tracks/read-track/ReadTrackCanvas';
import { applyImportedState, collectFrontendState } from '../../api/session';
import { setVariantsClassic } from '../variants/variantsClassicFlag';

vi.mock('../../components/tracks/read-track/ReadTrackCanvas', () => ({ drawReadTrack: vi.fn() }));
vi.mock('../../utils/analysisExport', async importOriginal => ({ ...await importOriginal<typeof import('../../utils/analysisExport')>(), downloadTextFile: vi.fn() }));
vi.mock('../../utils/svAlleleSplit', () => ({ splitBySv: vi.fn(async () => ({ label: 'test', counts: [1, 0, 0] })) }));
vi.mock('./IdentifyTab', () => ({ IdentifyTab: () => null, identifyLens: vi.fn(), lensIdentifyKey: () => '' }));
vi.mock('../altAllele/altAllelePanel', () => ({ openAltAllelePanel: vi.fn(async () => 'opened') }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const target = (datasetId: string, ref: number): InsertionLensTarget => ({
  datasetId, chrom: 'chr1', pos: ref, ref, len: 100, tolerance: 20, lenMin: 50, flank: 500,
});
const response = (ref: number): LensResponse => ({
  success: true, chrom: 'chr1', flank: 500,
  site: { pos: ref, tolerance: 20, len_min: 50, len_max: null },
  sv: { t: 'I', ref, len: 100, margin: 100 },
  cluster: { ref, len: 100, len_lo: 100, len_hi: 100, carriers: 1, reference: 0 },
  carriers: [], reference: [], excluded: { other_insert: 0, not_informative: 0 }, truncated: { carriers: 0, reference: 0 },
  consensus: { seq: 'ACGT', length: 4, n_reads: 1, seconds: 0 },
});

describe('lens actions belong to the current response identity', () => {
  let initial: ReturnType<typeof useBrowserStore.getState>;
  let container: HTMLDivElement;
  let root: Root;
  let pending: { url: URL; signal?: AbortSignal | null; resolve: (r: Response) => void; reject: (e: Error) => void }[];
  beforeEach(() => {
    initial = useBrowserStore.getState();
    resetPanelMemory();
    forgetRememberedState('insertion-lens');
    resetPreviewsForTests(true);
    vi.clearAllMocks();
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} });
    pending = [];
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
      pending.push({ url: new URL(url, 'http://x'), signal: init?.signal, resolve, reject });
    })));
    useBrowserStore.setState({
      chrom: 'chr1', start: 0, end: 10000, showDuplicateReads: false,
      datasets: [{ id: 'a', data_type: 'bam' }, { id: 'b', data_type: 'bam' }],
      panels: [
        { id: 'a', datasetId: 'a', contentType: 'dataset' },
        { id: 'b', datasetId: 'b', contentType: 'dataset' },
        { id: 'lens', contentType: 'insertion-lens', insertionLens: target('a', 1000) },
      ],
    } as any);
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetPreviewsForTests(false);
    setVariantsClassic(false, false);
    useBrowserStore.setState(initial, true);
  });

  it('shows a resource refusal while keeping ordinary inspection and disabling consensus actions', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    const data = response(1000);
    delete data.consensus;
    data.consensus_resource = { status: 'budget_exceeded', reason: 'alignment_pair', parameters: { cells: 30_000_000 },
      complete: false, budget_version: 'reconstruction:v1' };
    await act(async () => { pending[0].resolve(new Response(JSON.stringify(data))); });
    expect(container.querySelector('[data-testid="insertion-lens-resource"]')?.textContent).toContain('budget exceeded');
    expect((container.querySelector('[data-testid="insertion-lens-identify"]') as HTMLButtonElement).disabled).toBe(true);
    expect(container.textContent).toContain('All inserts FASTA');
    // (an insertion is named between two bases, as Find names it: audit 63 G5 #23)
    expect(container.querySelector('[data-testid="insertion-lens-position"]')?.textContent).toBe('chr1:1,000^1,001');
  });
  const finish = async (index: number, ref: number) => {
    await act(async () => { pending[index].resolve(new Response(JSON.stringify(response(ref)))); });
  };
  it('forwards workspace flanks and reloads when the flank selector changes', async () => {
    const workspace:any={query:{dataset_id:'a',chrom:'chr1',start:0,end:10000,target:{}},calls:{targets:[],evidence_policy:{include_putative:true,include_conflicting:false,include_ambiguous:false,include_duplicates:false}}};
    act(()=>setInsertionLensState({...target('a',1000),workspace}, 'insertion-lens'));
    await act(async()=>root.render(<InsertionLensPanel/>));
    const body=()=>JSON.parse((vi.mocked(fetch).mock.calls.at(-1)![1] as RequestInit).body as string);
    expect(body().flank).toBe(500);
    await finish(0,1000);
    const selector=[...container.querySelectorAll('select')].find(el=>[...el.options].some(o=>o.value==='1000'))!;
    await act(async()=>{selector.value='1000';selector.dispatchEvent(new Event('change',{bubbles:true}));});
    expect(pending).toHaveLength(2);
    expect(body()).toMatchObject({flank:1000,frozen_calls:workspace.calls});
  });
  it('saves footprint grouping and reverses the lens without refetching or changing its cohort', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    const grouping = [...container.querySelectorAll('select')].find(el => [...el.options].some(o => o.value === 'nuc'))!;
    await act(async () => { grouping.value = 'nuc'; grouping.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(container.querySelector('[data-testid="lens-footprint-groups"]')?.textContent).toContain('0 patterns');
    expect(pending).toHaveLength(1);
    const saved = useBrowserStore.getState().panels.find(p => p.contentType === 'insertion-lens')!.insertionLens as InsertionLensTarget;
    expect(saved.footprintGrouping).toBe('nuc');
    await act(async () => { setInsertionLensState({ ...saved, reversed: true }, 'insertion-lens'); });
    expect(pending).toHaveLength(1);
    expect((useBrowserStore.getState().panels.find(p => p.contentType === 'insertion-lens')!.insertionLens as InsertionLensTarget).footprintGrouping).toBe('nuc');
  });
  const actions = () => container.querySelector('[data-testid="insertion-lens-split"]');

  it('keeps ambiguous clips out of the default drawn/split cohort without changing confirmed counts on opt-in', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    const data = response(1000);
    data.cluster = { ...data.cluster, carriers: 24, confirmed: 24, putative: 0, conflicting: 0,
      ambiguous: 3, evidence_total: 27, cigar: 24, clipped: 3, hard: 1, reference: 16 };
    data.carriers = Array.from({ length: 27 }, (_, i) => ({ id: `synthetic-${i}`, strand: '+' as const,
      kind: i < 24 ? 'cigar' as const : 'clip' as const, evidence_level: i < 24 ? 'confirmed' as const : 'ambiguous' as const,
      ref: 1000, ref_end: 1000, len: 100, read: { id: `synthetic-${i}`, intervals: [] } }));
    // Capture the same rows passed to the production renderer, without a
    // browser canvas, rather than asserting only a mocked split flag.
    await act(async () => { pending[0].resolve(new Response(JSON.stringify(data))); });
    const drawnCarriers = () => vi.mocked(drawReadTrack).mock.calls
      .filter(([q]) => q.canvas === container.querySelector('[data-testid="insertion-lens-carriers"]')).at(-1)?.[0].displayReads;
    expect(drawnCarriers()).toHaveLength(24);
    const count = () => container.querySelector('[data-testid="insertion-lens-carriers-count"]')?.textContent;
    expect(count()).toBe('24 of 40 informative (60%)');
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenLastCalledWith(expect.objectContaining({ includePutative: true, includeConflicting: false, includeAmbiguous: false }), expect.anything());

    const ambiguous = [...container.querySelectorAll('label')].find(l => l.textContent?.includes('Include ambiguous'))!.querySelector('input')!;
    await act(async () => { ambiguous.click(); });
    expect(drawnCarriers()).toHaveLength(27);
    expect(count()).toBe('24 of 40 informative (60%)');
    expect(pending).toHaveLength(1);
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenLastCalledWith(expect.objectContaining({ includePutative: true, includeConflicting: false, includeAmbiguous: true }), expect.anything());
  });

  it('makes old actions unavailable while another dataset loads and uses only its new coordinates', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    expect(actions()).not.toBeNull();
    await act(async () => { setInsertionLensState(target('b', 2000), 'insertion-lens'); });
    expect(actions()).toBeNull();
    expect(container.querySelector('[data-testid="insertion-lens-identify"]')).toBeNull();
    expect(container.querySelector('[data-testid="insertion-lens-open-alt-allele"]')).toBeNull();
    expect(container.querySelector('[data-testid="insertion-lens-summary"]')).toBeNull();
    expect(pending[1].url.searchParams.get('dataset_id')).toBe('b');
    await finish(1, 2000);
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenCalledWith(expect.objectContaining({ datasetId: 'b' }), { t: 'I', ref: 2000, len: 100 });
    await act(async () => { (container.querySelector('[data-testid="insertion-lens-identify"]') as HTMLButtonElement).click(); });
    expect(identifyLens).toHaveBeenCalledWith(expect.objectContaining({ sv: expect.objectContaining({ ref: 2000 }) }), 'b', expect.anything());
    await act(async () => { (container.querySelector('[data-analysis-tab="lens"]') as HTMLButtonElement).click(); });
    await act(async () => { (container.querySelector('[data-testid="insertion-lens-open-alt-allele"]') as HTMLButtonElement).click(); });
    expect(openAltAllelePanel).toHaveBeenCalledWith(expect.objectContaining({ datasetId: 'b', ref: 2000 }));
  });

  it('defaults to putative, excludes ambiguous, and forwards explicit evidence choices to splitting', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    const input = (label: string) => [...container.querySelectorAll('label')].find(l => l.textContent?.includes(label))!.querySelector('input')!;
    expect(input('Include putative').checked).toBe(true);
    expect(input('Include ambiguous').checked).toBe(false);
    expect(input('Include conflicting').checked).toBe(false);
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenLastCalledWith(expect.objectContaining({ includePutative: true, includeAmbiguous: false }), expect.anything());
    act(() => { input('Include putative').click(); input('Include ambiguous').click(); input('Include conflicting').click(); });
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenLastCalledWith(expect.objectContaining({ includePutative: false, includeAmbiguous: true, includeConflicting: true }), expect.anything());
    expect(useBrowserStore.getState().panels.find(p => p.id === 'lens')?.insertionLens)
      .toMatchObject({ includePutative: false, includeAmbiguous: true, includeConflicting: true });
    const saved = JSON.parse(JSON.stringify(collectFrontendState()));
    act(() => { root.render(null); useBrowserStore.setState({ panels: [] }); });
    // The lens panel as 3.2.0 restores it (the classic layout); 3.2.1's merge into Variants: variantsMigration.test.ts.
    setVariantsClassic(true, false);
    act(() => applyImportedState({ datasets: [], overlays: [], has_fasta: false, frontend: saved,
      viewport: { chrom: 'chr1', start: 0, end: 10000 } }));
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(1, 1000);
    expect(input('Include putative').checked).toBe(false);
    expect(input('Include conflicting').checked).toBe(true);
    expect(input('Include ambiguous').checked).toBe(true);
    await act(async () => { (actions() as HTMLButtonElement).click(); });
    expect(splitBySv).toHaveBeenLastCalledWith(expect.objectContaining({ includePutative: false, includeAmbiguous: true, includeConflicting: true }), expect.anything());
  });

  it.each(['putative', 'conflicting', 'ambiguous', 'confirmed'] as const)('hatches a soft-clipped %s row without hard-clipped rows', async evidence_level => {
    const rect = vi.fn();
    const context = new Proxy({ rect, measureText: () => ({ width: 10 }) }, {
      get: (obj, key) => key in obj ? obj[key as keyof typeof obj] : () => {},
    }) as unknown as CanvasRenderingContext2D;
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(context);
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => p.id === 'lens' ? {
      ...p, insertionLens: { ...target('a', 1000), includeConflicting: true, includeAmbiguous: true },
    } : p) }));
    await act(async () => { root.render(<InsertionLensPanel />); });
    const data = response(1000);
    data.carriers = [{ id: 'soft', strand: '+', kind: 'clip', partial: 'start', evidence_level,
      ref: 1000, ref_end: 1000, len: 100, read: { id: 'soft', intervals: [[0, 50, 50]] } }];
    await act(async () => { pending[0].resolve(new Response(JSON.stringify(data))); });
    expect(rect.mock.calls.some(args => args[3] === 7)).toBe(evidence_level !== 'confirmed');
  });

  it('invalidates response actions and export identity when conflict thresholds change', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    expect(actions()).not.toBeNull();
    await act(async () => { useBrowserStore.getState().setSvConflictOptions({ max_distance: 5000 }); });
    expect(actions()).toBeNull();
    expect(JSON.parse(pending[1].url.searchParams.get('conflict_options')!)).toMatchObject({ max_distance: 5000 });
    await finish(1, 1000);
    expect(actions()).not.toBeNull();
  });

  it('ignores late responses, including returning to the same dataset and target', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await act(async () => { setInsertionLensState(target('b', 2000), 'insertion-lens'); });
    await act(async () => { setInsertionLensState(target('a', 1000), 'insertion-lens'); });
    await finish(0, 9999); // cancelled first request for A
    await finish(1, 8888); // cancelled B
    expect(actions()).toBeNull();
    await finish(2, 1000);
    expect(actions()).not.toBeNull();
    expect(container.textContent).not.toContain('9,999');
    expect(container.textContent).not.toContain('8,888');
  });

  it('invalidates actions on duplicate changes and leaves them unavailable on request failure', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    await act(async () => { useBrowserStore.setState({ showDuplicateReads: true }); });
    expect(actions()).toBeNull();
    expect(pending[1].url.searchParams.get('include_duplicates')).toBe('true');
    await act(async () => { pending[1].reject(new Error('injected load failure')); });
    expect(actions()).toBeNull();
    expect(container.textContent).toContain('injected load failure');
  });

  it('discards a sequence export if its originating response has been replaced', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    const button = [...container.querySelectorAll('button')].find(b => b.textContent === 'All inserts FASTA')!;
    await act(async () => { button.click(); });
    expect(pending[1].url.searchParams.get('dataset_id')).toBe('a');
    expect(pending[1].url.searchParams.get('ref')).toBe('1000');
    await act(async () => { setInsertionLensState(target('b', 2000), 'insertion-lens'); });
    expect(pending[1].signal?.aborted).toBe(true);
    await finish(2, 2000);
    await finish(1, 1000);
    expect(downloadTextFile).not.toHaveBeenCalled();
  });

  it('audit 63 D-note: a seek with no insertion near the click is said neutrally; a failed lookup stays an error', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await act(async () => { setInsertionLensState({ datasetId: 'b', chrom: 'chr1', pos: 2000, seek: true }, 'insertion-lens'); });
    const seek = pending.findIndex(p => p.url.pathname === '/api/insertions/clusters');
    await act(async () => { pending[seek].resolve(new Response(JSON.stringify({ success: true, clusters: [] }))); });
    expect(container.querySelector('[data-testid="insertion-lens-seek-empty"]')?.textContent).toContain('No insertion of 50 bp');
    expect(container.querySelector('[role="alert"]')).toBeNull();
    await act(async () => { setInsertionLensState({ datasetId: 'b', chrom: 'chr1', pos: 3000, seek: true }, 'insertion-lens'); });
    const again = pending.map(p => p.url.pathname).lastIndexOf('/api/insertions/clusters');
    await act(async () => { pending[again].resolve(new Response(JSON.stringify({ success: false, error: 'not a BAM', clusters: [] }))); });
    expect(container.querySelector('[role="alert"]')?.textContent).toBe('not a BAM');
    expect(container.querySelector('[data-testid="insertion-lens-seek-empty"]')).toBeNull();
  });

  it('G4 #16: a seek answered after another variant became the focus never replaces it', async () => {
    useBrowserStore.setState(s => ({ panels: [...s.panels, { id: 'v', contentType: 'variants', variants: { focus: { kind: 'sv', id: 'I:500:100' } } }] }) as any);
    await act(async () => { root.render(<InsertionLensPanel />); });
    await act(async () => { setInsertionLensState({ datasetId: 'b', chrom: 'chr1', pos: 2000, seek: true }, 'insertion-lens'); });
    const seek = pending.findIndex(p => p.url.pathname === '/api/insertions/clusters');
    await act(async () => { useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants'
      ? { ...p, variants: { focus: { kind: 'sv', id: 'D:900:300' } } } : p)) }) as any); });
    await act(async () => { pending[seek].resolve(new Response(JSON.stringify({ success: true,
      clusters: [{ ref: 2000, len: 100, len_lo: 100, len_hi: 100, carriers: 3, reference: 2 }] }))); });
    // (the superseded seek is cleared too: it never runs again, G5 #19)
    const lens = useBrowserStore.getState().panels.find(p => p.contentType === 'insertion-lens')?.insertionLens as any;
    expect(lens).toBeUndefined();
    expect((useBrowserStore.getState().panels.find(p => p.contentType === 'variants') as any).variants.focus.id).toBe('D:900:300');
  });

  it('G5 #19: a seek re-run after its focus was replaced (remount, option change) never asks nor captures the new focus', async () => {
    const focusA = { kind: 'sv', id: 'I:500:100' };
    useBrowserStore.setState(s => ({ panels: [...s.panels, { id: 'v', contentType: 'variants', variants: { focus: { kind: 'sv', id: 'D:900:300' } } }] }) as any);
    await act(async () => { root.render(<InsertionLensPanel />); });
    const before = pending.filter(p => p.url.pathname === '/api/insertions/clusters').length;
    // a seek asked under focus A, mounted after B became the focus
    await act(async () => { setInsertionLensState({ datasetId: 'b', chrom: 'chr1', pos: 2000, seek: true, gen: 7, focusAt: JSON.stringify(focusA) } as any, 'insertion-lens'); });
    await act(async () => { useBrowserStore.setState({ svConflictOptions: { minClip: 99 } } as any); });
    expect(pending.filter(p => p.url.pathname === '/api/insertions/clusters').length).toBe(before);
    expect(useBrowserStore.getState().panels.find(p => p.contentType === 'insertion-lens')?.insertionLens).toBeUndefined();
  });

  it('invalidates a loaded response on seek, clear and a dataset revision', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    await finish(0, 1000);
    await act(async () => { useBrowserStore.setState(s => ({ refreshGeneration: s.refreshGeneration + 1 })); });
    expect(actions()).toBeNull();
    await finish(1, 1000);
    await act(async () => { setInsertionLensState({ datasetId: 'b', chrom: 'chr1', pos: 2000, seek: true }, 'insertion-lens'); });
    expect(actions()).toBeNull();
    await act(async () => { setInsertionLensState(null, 'insertion-lens'); });
    await finish(2, 2000); // ignored seek response
    expect(actions()).toBeNull();
  });
  it('sends the panel view only with Spanning reads only (audit 63 M2 #7)', async () => {
    await act(async () => { root.render(<InsertionLensPanel />); });
    const lensUrl = () => pending.map(p => p.url).filter(u => u.pathname === '/api/insertions/lens').at(-1)!;
    expect(lensUrl().searchParams.get('view_start')).toBeNull();
    await act(async () => { useBrowserStore.setState({ spanningOnly: true } as any); });
    expect(lensUrl().searchParams.get('view_start')).toBe('0');
    expect(lensUrl().searchParams.get('view_end')).toBe('10000');
    await act(async () => { useBrowserStore.setState({ start: 500, end: 9000 } as any); });
    expect(lensUrl().searchParams.get('view_start')).toBe('500');
  });
});
