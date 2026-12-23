/** Graph carriers (3.2): the card's settings and their defaults, the insertion a selection names, per-panel read sets
 * (haplotype panels get their haplotype's reads), select / keep only / clear (other filters stay), the notebook's
 * operations, the menu entries, and the card's table from server units (the shared golden's engine). */
import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import type { PanelConfig } from '../../../types';
import type { GraphSelection } from '../inspection';
import { applyFilter, applyGraphCarriersUpdate, applyOwnedFilter, applySelection, clearCarrierFilter, restoreFilters, featureRefFromSelection, graphQuantSnapshot, panelReadIds, readsByStatus } from './actions';
import { carrierMenuEntries, handleCarrierMenu, useCarrierNotice } from './menu';
import { DEFAULT_GRAPH_QUANT_SETTINGS, normalizeGraphQuant, normalizeGraphQuantSettings, registerGraphQuantState, requestOptions } from './store';
import { graphQuantResult } from './GraphQuantCard';

registerGraphQuantState();

const sel = (over: Partial<GraphSelection> = {}): GraphSelection => ({
  schema: 1, kind: 'graph-difference', what: 'insertion', panelId: 'host', registrationId: 'g1',
  revisions: { package: 'p', graph: 'g', db: 'd', maps: 'm' }, targetBinding: 'grch38_chr3', targetReference: null, contig: 'chr3',
  target: { start: 1100, end: 1100 }, locusKey: 'b1', selectedAllele: 'a1',
  alleles: [{ id: 'a1', paths: ['mat_chr3'], bp: 310, status: 'ok', inverted: false, source: [] }], base: { paths: ['pat_chr3'], bp: 0 },
  unavailable: [], occurrence: null, complete: true, provenance: 'direct', canonical: null, reads: null, ...over,
} as GraphSelection);

const panel = (id: string, datasetId: string, over: Partial<PanelConfig> = {}) => ({ id, contentType: 'dataset', datasetId, stateKey: `${datasetId}:${id}`, subTracks: [], ...over }) as unknown as PanelConfig;

const CARRIERS = { reads: [
  { dataset: 'L', id: 'r1', aid: 'r1#a', path: 'mat_chr3', hap: 'MAT', status: 'carrier', evidence: 'path' },
  { dataset: 'L', id: 'r2', aid: 'r2#a', path: 'pat_chr3', hap: 'PAT', status: 'non-carrier', evidence: 'path' },
  { dataset: 'N', id: 'r1', aid: 'r1', path: 'grch38_chr3', hap: null, status: 'carrier', evidence: 'cigar' },
  { dataset: 'N', id: 'r9', aid: 'r9', path: 'grch38_chr3', hap: null, status: 'not covering', evidence: null },
] } as never;

beforeEach(() => {
  useBrowserStore.setState({ panels: [panel('host', 'L', { liftHap: 'MAT', viewMode: 'graph' } as never), panel('pat', 'L', { liftHap: 'PAT', collapsed: true }), panel('nat', 'N')],
    selectedReadIds: {}, filteredReadIds: {}, readFilterSources: {} } as never);
});

describe('graph Quantify settings', () => {
  it('defaults every tunable as the design and the server say, and normalizes bad values', () => {
    expect(DEFAULT_GRAPH_QUANT_SETTINGS).toMatchObject({ part: 'interior', comparison: 'carriers-datasets', axis: 'scaled', junction: 150, margin: 50, opening_bp: 150, flank: 500 });
    expect(normalizeGraphQuantSettings({ axis: 'bp', margin: -5, part: 'nodes', measures: ['layer:fire', 'fp:x'] })).toMatchObject({ axis: 'bp', margin: 0, part: 'interior', measures: ['layer:fire'] });
    expect(requestOptions(DEFAULT_GRAPH_QUANT_SETTINGS, true)).toMatchObject({ spanning: true, axis: 'scaled' });
    expect(requestOptions(DEFAULT_GRAPH_QUANT_SETTINGS, true)).not.toHaveProperty('comparison');
    expect(normalizeGraphQuant({ settings: { axis: 'bp' }, open: { panelId: 'x' } })).toMatchObject({ version: 1, open: null, settings: { axis: 'bp' } });
  });
  it('is saved with the session and set by the store action', () => {
    useBrowserStore.getState().setGraphQuantSettings({ axis: 'bp' });
    expect(useBrowserStore.getState().graphQuant.settings.axis).toBe('bp');
    expect((graphQuantSnapshot().settings as { axis: string }).axis).toBe('bp');
    useBrowserStore.getState().setGraphQuantSettings({ axis: 'scaled' });
  });
});

describe('carriers of a graph insertion', () => {
  it('names insertions only (an empty target span)', () => {
    expect(featureRefFromSelection(sel())).toMatchObject({ target: 'grch38_chr3', position: 1100, bp: 310, registrationId: 'g1' });
    expect(featureRefFromSelection(sel({ what: 'deletion', target: { start: 1100, end: 1400 } }))).toBeNull();
    expect(carrierMenuEntries(sel()).map(e => e.kind === 'item' ? e.action : e.id)).toEqual(['gc:quantify', 'carriers']);
    expect(carrierMenuEntries(sel({ what: 'substitution' }))).toEqual([]);
  });
  it('gives every panel of a dataset the dataset\'s whole set (one molecule set across a graph\'s members)', () => {
    const reads = readsByStatus(CARRIERS, ['carrier']);
    expect(reads).toEqual({ L: { MAT: ['r1'] }, N: { '': ['r1'] } });
    const per = Object.fromEntries(panelReadIds(useBrowserStore.getState().panels, reads).map(x => [x.key, [...x.ids]]));
    expect(per).toEqual({ 'L:host': ['r1'], 'L:pat': ['r1'], 'N:nat': ['r1'] });
    // A dataset with no matching reads is still listed (empty): keep only empties its panels, a replace clears them.
    expect(readsByStatus(CARRIERS, ['non-carrier'])).toEqual({ L: { PAT: ['r2'] }, N: {} });
    const non = Object.fromEntries(panelReadIds(useBrowserStore.getState().panels, readsByStatus(CARRIERS, ['non-carrier'])).map(x => [x.key, [...x.ids]]));
    expect(non['N:nat']).toEqual([]);
    // A dataset evaluated with no rows at all (its observation, no reads) is listed too.
    expect(readsByStatus({ ...(CARRIERS as object), observations: [{ dataset: 'Z' }] } as never, ['carrier'])).toEqual({ Z: {}, L: { MAT: ['r1'] }, N: { '': ['r1'] } });
  });
  it('the link back puts back only filters it still owns (a newer filter stays)', () => {
    const snap = applyOwnedFilter({ N: { '': ['r9'] } }, 'card: a bar');
    useBrowserStore.getState().setFilteredReadIds('N:nat', new Set(['newer']), { target: 'analysis-filter', label: 'newer' } as never);
    restoreFilters(snap, 'card: a bar');
    expect([...useBrowserStore.getState().filteredReadIds['N:nat']!]).toEqual(['newer']);
  });
  it('the card\'s link back owns its filter: releasing it puts back the menu\'s keep-only filter', () => {
    applyFilter(readsByStatus(CARRIERS, ['carrier']), 'menu: carriers');
    const menuIds = [...useBrowserStore.getState().filteredReadIds['N:nat']!];
    const snap = applyOwnedFilter({ N: { '': ['r9'] } }, 'card: a bar');
    expect([...useBrowserStore.getState().filteredReadIds['N:nat']!]).toEqual(['r9']);
    restoreFilters(snap);
    expect([...useBrowserStore.getState().filteredReadIds['N:nat']!]).toEqual(menuIds);
    expect(useBrowserStore.getState().readFilterSources['N:nat']?.label).toBe('menu: carriers');
    clearCarrierFilter();
  });
  it('selects (replace or add), keeps only, and clears only its own filter', () => {
    applySelection(readsByStatus(CARRIERS, ['carrier']));
    expect([...useBrowserStore.getState().selectedReadIds['N:nat']]).toEqual(['r1']);
    applySelection(readsByStatus(CARRIERS, ['not covering']), 'add');
    expect([...useBrowserStore.getState().selectedReadIds['N:nat']].sort()).toEqual(['r1', 'r9']);
    useBrowserStore.getState().setFilteredReadIds('L:pat', new Set(['keep']), { target: 'analysis-filter', label: 'mine' } as never);
    applyFilter(readsByStatus(CARRIERS, ['non-carrier']), 'x');
    expect([...useBrowserStore.getState().filteredReadIds['L:pat']!]).toEqual(['r2']);
    expect([...useBrowserStore.getState().filteredReadIds['L:host']!]).toEqual(['r2']);
    expect(useBrowserStore.getState().readFilterSources['L:pat']?.target).toBe('graph-carriers');
    clearCarrierFilter();
    expect([...useBrowserStore.getState().filteredReadIds['L:pat']!]).toEqual(['keep']);
    expect(useBrowserStore.getState().readFilterSources['L:pat']?.target).toBe('analysis-filter');
  });
  it('applies the notebook\'s operations', () => {
    applyGraphCarriersUpdate({ op: 'select', mode: 'replace', which: ['carrier'], reads: { N: { '': ['r1'] } } });
    expect([...useBrowserStore.getState().selectedReadIds['N:nat']]).toEqual(['r1']);
    applyGraphCarriersUpdate({ op: 'filter', which: ['carrier'], reads: { N: { '': ['r1'] } }, feature: 'ins:t:1-2:abc' });
    expect(useBrowserStore.getState().readFilterSources['N:nat']?.target).toBe('graph-carriers');
    applyGraphCarriersUpdate({ op: 'clear' });
    expect(useBrowserStore.getState().readFilterSources['N:nat'] ?? null).toBeNull();
    applyGraphCarriersUpdate({ op: 'settings', settings: { junction: 200 }, open: true, feature: 'ins:grch38_chr3:1099-1100:abc',
      registration_id: 'g1', revisions: { package: 'p', graph: 'g', db: 'd', maps: 'm' }, contig: 'chr3', bp: 310 });
    const g = useBrowserStore.getState().graphQuant;
    expect(g.settings.junction).toBe(200);
    expect(g.open).toMatchObject({ panelId: 'host', ref: { id: 'ins:grch38_chr3:1099-1100:abc', position: 1100, target: 'grch38_chr3' } });
    applyGraphCarriersUpdate({ op: 'settings', open: false, settings: { junction: 150 } });
    expect(useBrowserStore.getState().graphQuant.open).toBeNull();
  });
});

describe('menu outcomes', () => {
  it('a real-data outcome is a notice, never an error; a failed request is the error', async () => {
    const onError = vi.fn();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ feature: { id: 'ins:t:1-2:a', bp: 300 },
      reads: [{ dataset: 'L', id: 'r1', aid: 'r1', path: 'mat', hap: 'MAT', status: 'carrier', evidence: 'path' }],
      notes: ['No non-carriers are present in L: every read covering this insertion carries it, so its carriers are shown on their own.'],
      counts: {}, observations: [], options: {} }), { status: 200 }));
    handleCarrierMenu('gc:select-non', sel(), 'host', onError);
    await vi.waitFor(() => expect(useCarrierNotice.getState().text).toContain('No non-carriers are present'));
    expect(onError).not.toHaveBeenCalled();
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ error: { code: 'feature_changed', message: 'changed' } }), { status: 409 }));
    handleCarrierMenu('gc:select', sel(), 'host', onError);
    await vi.waitFor(() => expect(onError).toHaveBeenCalledWith('changed'));
    fetchMock.mockRestore();
  });
});

describe('the card\'s table', () => {
  it('is the engine\'s table over the server\'s units and groups (the shared golden)', () => {
    const ROOT = path.resolve(__dirname, '../../../../../..');
    const input = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/graph_input.json'), 'utf8'));
    const golden = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/graph_golden.json'), 'utf8'));
    const c = input.cases[0];
    const res = { measures: c.defs, data: Object.fromEntries(Object.entries(c.units).map(([k, u]) => [k, { units: u }])), groups: c.groups,
      assignments: c.assignments, boundsBp: c.boundsBp } as never;
    const spec = { ...useBrowserStore.getState().graphQuant.spec, ...c.spec };
    const r = graphQuantResult(res, spec);
    expect(JSON.parse(JSON.stringify(r.cells))).toEqual(golden[c.name].result.cells);
  });
  it('runs no test of equal shares when there is no comparison (carriers only)', () => {
    const ROOT = path.resolve(__dirname, '../../../../../..');
    const input = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/graph_input.json'), 'utf8'));
    const c = input.cases.find((x: { name: string }) => x.name === 'homozygous_carriers_only');
    const res = { measures: c.defs, data: Object.fromEntries(Object.entries(c.units).map(([k, u]) => [k, { units: u }])), groups: c.groups,
      assignments: c.assignments, boundsBp: c.boundsBp, noComparison: true } as never;
    const r = graphQuantResult(res, { ...useBrowserStore.getState().graphQuant.spec, test: 'chi2' });
    expect(Object.values(r.tests).every(t => t == null)).toBe(true);
  });
});

describe('carrier actions read the displayed cohort (Codex audit 63 G6 #2)', () => {
  it('Select and Split send the panel\'s Keep only; Keep only carriers (which replaces it) does not', async () => {
    const { runCarrierAction } = await import('./actions');
    const bodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body)));
      return new Response(JSON.stringify({ reads: [], feature: { bp: 310 }, notes: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    useBrowserStore.setState({ chrom: 'chr3', start: 1000, end: 1200, selectedDatasets: new Set(), panels: [panel('p', 'N')],
      filteredReadIds: { 'N:p': new Set(['r1']) } } as never);
    const ref = featureRefFromSelection(sel())!;
    for (const a of ['select', 'split', 'filter'] as const) await runCarrierAction(a, ref).catch(() => null);
    vi.unstubAllGlobals();
    expect(bodies.map(b => (b.read_ids as Record<string, string[]> | undefined)?.N ?? null)).toEqual([['r1'], ['r1'], null]);
  });
});
