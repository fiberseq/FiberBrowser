/** Quantify window as an analysis panel (3.1.2): the panel and `windowQuant.openIn` stay in step whichever side moves
 *  (the panel's ×, its tile, Python's open_quantify, the cluster card, a 3.1.1 session saved with the card open), and
 *  closing keeps the inputs but ends Select window mode. */
import '../testSetup';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { registerWindowQuant } from './register';
import { QUANT_PANEL, openQuantifyFor, quantPanelSyncAction } from './panel';
import { getAnalysisPanel } from '../../plugins/registry';
import { applyImportedState } from '../../api/session';
import { relativeAxisRowAnchor } from './relativeAxisBand';
import { isMetaChrom } from '../metaLocus/metaChrom';

registerWindowQuant();
const st = () => useBrowserStore.getState();
const quantPanel = () => st().panels.find(p => p.contentType === QUANT_PANEL);

describe('Quantify window panel', () => {
  beforeEach(() => {
    const p = quantPanel();
    if (p) st().closeAnalysisPanel(p.id);
    st().setQuantOpen(null);
    st().setQuantSelecting(false);
  });

  it('is a registered analysis panel with an amber header apart from Transcription', () => {
    const plugin = getAnalysisPanel(QUANT_PANEL)!;
    expect(plugin.label).toBe('Quantify window');
    expect(plugin.headerColor).not.toBe(getAnalysisPanel('transcription-state')?.headerColor);
    expect(plugin.sessionKeys).toEqual(['windowQuant']);
  });

  it('openIn = track (the row\'s old button, Python) opens the panel; openIn = null closes it', () => {
    st().setQuantOpen('track');
    expect(quantPanel()).toBeTruthy();
    st().setQuantOpen(null);
    expect(quantPanel()).toBeUndefined();
  });

  it('the panel\'s own open and close (tile, ×) set openIn; closing ends Select window and keeps the inputs', () => {
    st().setQuantWindow({ chrom: 'chr1', from: 10, to: 90 });
    st().updateQuantSpec({ measures: ['layer:nuc'] });
    st().openAnalysisPanel(QUANT_PANEL);
    expect(st().windowQuant.openIn).toBe('track');
    st().setQuantSelecting(true);
    st().closeAnalysisPanel(quantPanel()!.id);
    expect(st().windowQuant.openIn).toBeNull();
    expect(st().quantSelecting).toBe(false);
    expect(st().windowQuant.window).toEqual({ chrom: 'chr1', from: 10, to: 90 });
    expect(st().windowQuant.spec.measures).toEqual(['layer:nuc']);
  });

  it('minimizing keeps it open but ends Select window mode', () => {
    st().setQuantOpen('track');
    st().setQuantSelecting(true);
    st().setPanelCollapsed(quantPanel()!.id, true);
    expect(st().windowQuant.openIn).toBe('track');
    expect(st().quantSelecting).toBe(false);
  });

  it('the cluster card taking the card closes the panel', () => {
    st().setQuantOpen('track');
    st().setQuantOpen('cluster');
    expect(quantPanel()).toBeUndefined();
    expect(st().windowQuant.openIn).toBe('cluster');
  });

  it('the decision table (sessions: a 3.1.1 one with only openIn, a 3.1.2 one with both)', () => {
    const wq = (openIn: 'track' | 'cluster' | null) => ({ ...st().windowQuant, openIn });
    const panel = [{ id: 'panel-quantify-window', contentType: QUANT_PANEL }] as never;
    expect(quantPanelSyncAction({ panels: [], windowQuant: wq(null) }, { panels: [], windowQuant: wq('track') })).toBe('open');
    expect(quantPanelSyncAction({ panels: [], windowQuant: wq(null) }, { panels: panel, windowQuant: wq('track') })).toBeNull();
    expect(quantPanelSyncAction({ panels: [], windowQuant: wq(null) }, { panels: panel, windowQuant: wq(null) })).toBe('set-track');
    expect(quantPanelSyncAction({ panels: panel, windowQuant: wq('track') }, { panels: [], windowQuant: wq('track') })).toBe('set-null');
    expect(quantPanelSyncAction({ panels: panel, windowQuant: wq('track') }, { panels: panel, windowQuant: wq(null) })).toBe('close');
  });

  const dsPanel = { id: 'panel-ds', contentType: 'dataset', datasetId: 'ds', subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 };
  const importSession = (frontend: Record<string, unknown>) => applyImportedState({
    datasets: [], overlays: [], has_fasta: false, viewport: { chrom: 'chr1', start: 1000, end: 2000 },
    frontend: { chrom: 'chr1', start: 1000, end: 2000, panels: [dsPanel], ...frontend },
  });

  it('a 3.1.1 session saved with the card open (openIn, no panel) opens the panel; its relative axis draws the band', () => {
    importSession({ windowQuant: { version: 1, window: null, openIn: 'track', axis: { mode: 'relative', anchor: 'centre' } } });
    expect(quantPanel()).toBeTruthy();
    expect(st().windowQuant.openIn).toBe('track');
    const { chrom, start, end } = st();
    expect(relativeAxisRowAnchor(st().windowQuant.axis, { chrom, start, end }, st().genes, isMetaChrom(chrom))?.pos).toBe(1500);
  });

  it('the same session over a view that already has the panel open keeps it open', () => {
    st().setQuantOpen('track');
    importSession({ windowQuant: { version: 1, window: null, openIn: 'track', axis: { mode: 'genome' } } });
    expect(quantPanel()).toBeTruthy();
    expect(st().windowQuant.openIn).toBe('track');
  });

  it('a session with the card closed, over an open panel, closes it; one without windowQuant too', () => {
    st().setQuantOpen('track');
    importSession({ windowQuant: { version: 1, window: null, openIn: null } });
    expect(quantPanel()).toBeUndefined();
    expect(st().windowQuant.openIn).toBeNull();
    st().setQuantOpen('track');
    importSession({});
    expect(quantPanel()).toBeUndefined();
    expect(st().windowQuant.openIn).toBeNull();
  });

  it('a 3.1.2 session saved with the panel open restores both', () => {
    importSession({ panels: [dsPanel, { id: 'panel-quantify-window', contentType: QUANT_PANEL, datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }],
      windowQuant: { version: 1, window: null, openIn: 'track' } });
    expect(st().panels.filter(p => p.contentType === QUANT_PANEL)).toHaveLength(1);
    expect(st().windowQuant.openIn).toBe('track');
  });

  it('undo / redo of the panel opening keep openIn in step', () => {
    st().pushSnapshot?.('before', { kind: 'view' } as never);
    st().openAnalysisPanel(QUANT_PANEL);
    st().pushSnapshot?.('open Quantify', { kind: 'view' } as never);
    expect(st().windowQuant.openIn).toBe('track');
    st().undo();
    expect(!!quantPanel()).toBe(st().windowQuant.openIn === 'track');
    st().redo();
    expect(!!quantPanel()).toBe(st().windowQuant.openIn === 'track');
  });

  it('Quantify window… from a panel\'s row narrows a wider selection to that panel (Codex 3.1.2 MED)', () => {
    const base = st().panels.filter(p => p.contentType !== 'dataset');
    const ds = (id: string, linkGroup?: string) => ({ id, contentType: 'dataset', datasetId: id, linkGroup } as unknown as (typeof base)[number]);
    useBrowserStore.setState({ panels: [...base, ds('A'), ds('B'), ds('C', 'g'), ds('D', 'g')] });
    // A and B both selected (B at another locus): from B's row, only B stays selected.
    st().clearDatasetSelection(); st().toggleDatasetSelection('A'); st().toggleDatasetSelection('B');
    openQuantifyFor('B');
    expect([...st().selectedDatasets].sort()).toEqual(['B']);
    // Already exactly that panel: unchanged. A linked panel brings its link group.
    openQuantifyFor('B');
    expect([...st().selectedDatasets]).toEqual(['B']);
    openQuantifyFor('D');
    expect([...st().selectedDatasets].sort()).toEqual(['C', 'D']);
    expect(quantPanel()).toBeTruthy();
    useBrowserStore.setState({ panels: base });
    st().clearDatasetSelection();
  });
});
