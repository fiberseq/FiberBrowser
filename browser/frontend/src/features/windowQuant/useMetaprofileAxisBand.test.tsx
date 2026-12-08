/** The relative axis band follows each panel (Codex 3.1.2 MEDs): its orientation is the panel's own (Each panel
 *  navigates, one panel reversed), and a panel at its own locus resolves a gene anchor from genes loaded for its view
 *  (padded as the main view's prefetch), not from the main view's genes. */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const calls = vi.hoisted(() => [] as Array<[string, number, number]>);
vi.mock('../../api/reference', async (orig) => ({
  ...(await orig<typeof import('../../api/reference')>()),
  getGenes: vi.fn(async (chrom: string, start: number, end: number, _o?: unknown, genome?: string | null) => {
    calls.push([chrom, start, end]);
    if (genome === 'alt') return { genes: [{ id: 'GA', name: 'GA', chrom, start: 1600, end: 1900, strand: '+' }] };
    return { genes: chrom === 'chr2' ? [{ id: 'G2', name: 'G2', chrom: 'chr2', start: 5600, end: 9000, strand: '+' }] : [] };
  }),
}));

import { useBrowserStore } from '../../stores/browserStore';
import { anchorGeneRange, resetOwnViewGenesForTests, useMetaprofileAxisBand, type MetaprofileAxisBand } from './useMetaprofileAxisBand';
import { AxisFrameControl, useAxisAnchor } from './AxisControls';
import { effectiveBounds } from './spec';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function probe(view: { chrom: string; start: number; end: number }, panelId: string) {
  const out: { band: MetaprofileAxisBand | null } = { band: null };
  const P = () => { out.band = useMetaprofileAxisBand().bandFor(view, panelId, null); return null; };
  return { out, P };
}

describe('useMetaprofileAxisBand', () => {
  it('a reversed panel in Each panel navigates gets a reversed band; the global view stays forward', () => {
    useBrowserStore.setState({
      panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A', reversed: true }, { id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B' }],
      navigationMode: 'perPanel', isReversed: false, chrom: 'chr1', start: 1000, end: 2000, genes: [],
      windowQuant: { ...useBrowserStore.getState().windowQuant, axis: { mode: 'relative', anchor: 'centre', gene: null, position: null } },
    } as never);
    const a = probe({ chrom: 'chr1', start: 1000, end: 2000 }, 'pA'), b = probe({ chrom: 'chr1', start: 1000, end: 2000 }, 'pB');
    const box = document.createElement('div'); const root = createRoot(box);
    act(() => root.render(<><a.P /><b.P /></>));
    expect(a.out.band?.reversed).toBe(true);
    expect(b.out.band?.reversed).toBe(false);
    act(() => root.unmount());
  });

  it('a panel at its own locus resolves its TSS anchor from genes loaded for its view, padded 1.5 views each side', async () => {
    resetOwnViewGenesForTests();
    calls.length = 0;
    useBrowserStore.setState({
      panels: [{ id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B', viewportOverride: { chrom: 'chr2', start: 5000, end: 6000 } }],
      navigationMode: 'perPanel', isReversed: false, chrom: 'chr1', start: 1000, end: 2000, genes: [],
      windowQuant: { ...useBrowserStore.getState().windowQuant, axis: { mode: 'relative', anchor: 'tss', gene: null, position: null } },
    } as never);
    const view = { chrom: 'chr2', start: 5000, end: 6000 };
    const b = probe(view, 'pB');
    const box = document.createElement('div'); const root = createRoot(box);
    act(() => root.render(<b.P />));
    expect(b.out.band).toBeNull();   // loading
    await act(async () => { await new Promise(r => setTimeout(r, 0)); });
    expect(calls).toEqual([['chr2', anchorGeneRange(view).start, anchorGeneRange(view).end]]);
    expect(anchorGeneRange(view)).toEqual({ start: 3500, end: 7500 });
    expect(b.out.band?.anchor.pos).toBe(5600);
    // Panning: while the new range loads, the band keeps the genes last loaded on that chromosome (no drop-out).
    const panned = probe({ chrom: 'chr2', start: 5100, end: 6100 }, 'pB');
    act(() => root.render(<panned.P />));
    expect(panned.out.band?.anchor.pos).toBe(5600);
    await act(async () => { await new Promise(r => setTimeout(r, 0)); });
    expect(calls.length).toBe(2);
    expect(panned.out.band?.anchor.pos).toBe(5600);
    act(() => root.unmount());
  });

  it('another assembly at the main coordinates uses its own genes, not the main assembly\'s (Codex port-3.2 MED)', async () => {
    resetOwnViewGenesForTests();
    useBrowserStore.setState({
      panels: [{ id: 'pM', contentType: 'dataset', datasetId: 'M', stateKey: 'M' }, { id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A', genome: 'alt' }],
      navigationMode: 'linked', isReversed: false, chrom: 'chr1', start: 1000, end: 2000,
      genes: [{ id: 'GM', name: 'GM', chrom: 'chr1', start: 1300, end: 1900, strand: '+' }],
      windowQuant: { ...useBrowserStore.getState().windowQuant, axis: { mode: 'relative', anchor: 'tss', gene: null, position: null } },
    } as never);
    const out: { main: MetaprofileAxisBand | null; alt: MetaprofileAxisBand | null; altAnchor: number | null } = { main: null, alt: null, altAnchor: null };
    const P = () => {
      const { bandFor } = useMetaprofileAxisBand();
      out.main = bandFor({ chrom: 'chr1', start: 1000, end: 2000 }, 'pM', null); out.alt = bandFor({ chrom: 'chr1', start: 1000, end: 2000 }, 'pA', 'alt');
      // The window controls and Quantify resolve the same anchor for that assembly's view.
      out.altAnchor = useAxisAnchor({ chrom: 'chr1', start: 1000, end: 2000, genome: 'alt' }).anchor?.pos ?? null;
      return null;
    };
    const box = document.createElement('div'); const root = createRoot(box);
    act(() => root.render(<P />));
    await act(async () => { await new Promise(r => setTimeout(r, 0)); });
    act(() => root.render(<P />));
    expect(out.main?.anchor.pos).toBe(1300);
    expect(out.alt?.anchor.pos).toBe(1600);
    expect(out.altAnchor).toBe(1600);
    act(() => root.unmount());
  });

  it('the window controls and the quantified bounds resolve the same anchor as the band for a panel at its own locus (Codex port-3.2 MED)', async () => {
    resetOwnViewGenesForTests();
    useBrowserStore.setState({
      panels: [{ id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B', viewportOverride: { chrom: 'chr2', start: 5000, end: 6000 } }],
      navigationMode: 'perPanel', isReversed: false, chrom: 'chr1', start: 1000, end: 2000, genes: [],
      windowQuant: { ...useBrowserStore.getState().windowQuant, axis: { mode: 'relative', anchor: 'tss', gene: null, position: null } },
    } as never);
    const view = { chrom: 'chr2', start: 5000, end: 6000 };
    const out: { anchor: number | null; band: number | null; resolved: ReturnType<typeof useAxisAnchor>['anchor'] } = { anchor: null, band: null, resolved: null };
    const P = () => {
      out.resolved = useAxisAnchor(view).anchor;
      out.anchor = out.resolved?.pos ?? null;
      out.band = useMetaprofileAxisBand().bandFor(view, 'pB', null)?.anchor.pos ?? null;
      return null;
    };
    const box = document.createElement('div'); const root = createRoot(box);
    act(() => root.render(<P />));
    await act(async () => { await new Promise(r => setTimeout(r, 0)); });
    act(() => root.render(<P />));
    expect(out.anchor).toBe(5600);
    expect(out.band).toBe(5600);
    // A saved relative −100…+100 window, bounded as useWindowQuant does (effectiveBounds with useAxisAnchor's anchor):
    // quantified at 5500–5700, not the whole view.
    const b = effectiveBounds({ ...useBrowserStore.getState().windowQuant.spec, bounds: 'window' }, { chrom: 'chr2', from: -100, to: 100, relative: true } as never, view,
      out.resolved);
    expect([b?.from, b?.to]).toEqual([5500, 5700]);
    act(() => root.unmount());
  });

  it('the x-axis gene picker of a panel at its own locus lists that view\'s genes, not the main view\'s', async () => {
    resetOwnViewGenesForTests();
    useBrowserStore.setState({
      panels: [{ id: 'pB', contentType: 'dataset', datasetId: 'B', stateKey: 'B', viewportOverride: { chrom: 'chr2', start: 5000, end: 6000 } }],
      navigationMode: 'perPanel', isReversed: false, chrom: 'chr1', start: 1000, end: 2000,
      genes: [{ id: 'GM', name: 'GM', chrom: 'chr1', start: 1300, end: 1900, strand: '+' }],
      windowQuant: { ...useBrowserStore.getState().windowQuant, axis: { mode: 'relative', anchor: 'tss', gene: null, position: null } },
    } as never);
    const box = document.createElement('div'); const root = createRoot(box);
    const view = { chrom: 'chr2', start: 5000, end: 6000 };
    act(() => root.render(<AxisFrameControl view={view} />));
    await act(async () => { await new Promise(r => setTimeout(r, 0)); });
    act(() => root.render(<AxisFrameControl view={view} />));
    expect(box.querySelector('[data-testid="quant-axis-frame-no-genes"]')).toBeNull();
    const picker = box.querySelector('[data-testid="quant-axis-frame-gene"]') as HTMLSelectElement | null;
    expect(picker?.options[0]?.textContent).toBe('nearest gene: G2');
    expect(box.querySelector('[data-testid="quant-axis-frame"]')?.getAttribute('data-anchor')).toBe('5600+');
    act(() => root.unmount());
  });
});
