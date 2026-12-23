/**
 * Δ and q in the Nucleosomes geometry table (HUB_32 P5): one Δ · q column per non-reference dataset from the hub's
 * Differential over the analysis' geometries; none and no request with one dataset open.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useHubWorkspaceFlagStore } from '../plots/hubWorkspaceFlag';
import { clearFindDeltaQCache } from '../hub/findDeltaQ';
import { fetchJson } from '../../api/sharedFetch';
import { GeometryClasses } from './GeometryClasses';
import type { NucGeoRun } from './geoRuns';
import type { NucGeometryResult, NucGeometryRow } from './types';
import type { RegSeries } from './RegularityView';

vi.mock('../../api/sharedFetch', async importOriginal => ({ ...(await importOriginal<typeof import('../../api/sharedFetch')>()), fetchJson: vi.fn() }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const obs = (full: number, molecules: number) => ({ molecules, full, partial: 0, callable: molecules, fullShare: full / molecules, partialShare: 0, callableShare: 1, score: 1.2 });
const geo = (id: string, start: number, end: number): NucGeometryRow => ({ id, kind: 'high', geometryId: id, start, end, width: end - start, openLeft: false, openRight: false,
  molecules: 100, patches: 60, startMad: 10, endMad: 12, score: 1.1, period: 180, parent: null, parentIndex: null, children: [],
  perObservation: { oA: obs(30, 50), oB: obs(10, 50) }, densityMatched: { dsA: .6, dsB: .2 } });
const res = { window: { chrom: 'chr1', start: 0, end: 5000 }, params: { patch: {}, geometry: {}, view: {} }, references: {}, errors: {}, nMolecules: 100, nPatches: 120,
  geometries: [geo('G1', 1000, 2000), geo('G2', 2500, 3600)], nested: [], stack: [], profiles: { edges: [], carriers: {}, none: [], share: {} }, patchStats: {}, assignments: {} } as unknown as NucGeometryResult;
const run: NucGeoRun = { panelId: 'a1', request: {} as never, result: res, datasets: ['dsA', 'dsB'], seriesDataset: { oA: 'dsA', oB: 'dsB' }, origin: null, updatedAt: 7 };
const series = [{ obsId: 'oA', datasetId: 'dsA', label: 'Embryo 2-4 h', seriesColor: '#2563eb', stateKey: 'k' }, { obsId: 'oB', datasetId: 'dsB', label: 'Embryo 6-8 h', seriesColor: '#dc2626', stateKey: 'k' }] as unknown as RegSeries[];
const row = (key: string, delta: number, q: number) => ({ key, label: key, kind: null, chrom: 'chr1', start: 0, end: 1, kA: 0, nA: 50, kB: 0, nB: 50,
  fracA: .2, fracB: .2 - delta, delta, deltaLo: null, deltaHi: null, log2or: null, log2orLo: null, log2orHi: null, p: q, q, strata: null, testable: true, reason: null });
const diffCalls = () => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).split('?')[0] === '/api/plots/differential');
const ds = (id: string, label: string) => ({ id, label, color: '#3b82f6' });

describe('Nucleosomes geometry table: Δ and q per dataset', () => {
  let container: HTMLDivElement; let root: Root;
  beforeEach(() => {
    clearFindDeltaQCache();
    vi.mocked(fetchJson).mockReset().mockImplementation(async (url: string) => (url.split('?')[0] === '/api/plots/differential'
      ? { rows: [row('G1', -.4, .001), row('G2', .05, .5)] } : {}) as never);
    useHubWorkspaceFlagStore.setState({ enabled: true });
    useBrowserStore.setState({ chrom: 'chr1', panels: [], selectedFeatures: [] } as any);
    container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
  });
  afterEach(() => { act(() => root.unmount()); container.remove(); });
  const render = async () => { await act(async () => root.render(<GeometryClasses res={res} run={run} series={series} pos={v => String(v)} span={g => `${g.start}-${g.end}`}
    kinds={['high']} kindFilter="all" setKindFilter={() => {}} />)); };

  it('two datasets: a Δ · q column for the second, from the Differential over the geometries', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsB', 'Embryo 6-8 h')] } as any);
    await render();
    expect(diffCalls()).toHaveLength(1);
    const body = JSON.parse(String((diffCalls()[0][1] as RequestInit).body));
    expect(body.groups).toMatchObject({ A: { datasets: ['dsB'] }, B: { datasets: ['dsA'] } });
    expect(body.features.map((f: any) => f.key)).toEqual(['G1', 'G2']);
    expect(body.features[0].refs).toHaveLength(1);
    const head = container.querySelector('[data-testid="find-delta-q-head"]')!;
    expect(head.textContent).toContain('Embryo 6-8 h');
    expect(head.getAttribute('title')).toMatch(/FDR-adjusted p/);
    const cells = [...container.querySelectorAll<HTMLElement>('[data-testid="find-delta-q"]')];
    expect(cells.map(c => c.textContent?.split(' q')[0])).toEqual(['−40 pp', '+5 pp']);
    expect(container.querySelector('[data-testid="nuc-geo-delta-q-note"]')).not.toBeNull();
  });

  it('two open, the analysis on one of them: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsC', 'Other')] } as any);
    await render();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });

  it('one dataset: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h')] } as any);
    await render();
    expect(container.querySelector('[data-testid="find-delta-q-head"]')).toBeNull();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });
});
