/**
 * Δ and q in the Footprints class list (HUB_32 P5, mock 02): one Δ · q column per non-reference dataset, from the hub's
 * Differential (/api/plots/differential); none and no request with one dataset open, or with the hub workspace off.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { useConsensusViewStore } from '../../../stores/consensusViewStore';
import { useHubWorkspaceFlagStore } from '../../../features/plots/hubWorkspaceFlag';
import { clearFindDeltaQCache } from '../../../features/hub/findDeltaQ';
import { fetchJson } from '../../../api/sharedFetch';
import { RecallerClassTable } from './RecallerClassTable';

vi.mock('../../../api/sharedFetch', async importOriginal => ({ ...(await importOriginal<typeof import('../../../api/sharedFetch')>()), fetchJson: vi.fn() }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const r = (prevalence: number) => ({ prevalence, prevalence_edge: prevalence, prevalence_loose: prevalence, molecules: 100, prevalence_lower_bound: 0,
  broader: 0, other_shape: 0, accessible: 1 - prevalence, support_gain_nats: 20, supported: true, resolution_nats: 12, resolved: true, spots: '',
  L0: 0, L1: 1, R0: 2, R1: 3, unknown_accessible_fraction: .5, efficiency: null });
const catalog = {
  cr_mode: 'lattice_recaller', region: { chrom: 'chr1', start: 0, end: 1000 },
  datasets: {
    dsA: { catalog: [{ family: 'class_001', consensus_start: 100, consensus_end: 140, recaller: { pooled: r(.41) } },
      { family: 'class_002', consensus_start: 300, consensus_end: 330, recaller: { pooled: r(.2) } }] },
    dsB: { catalog: [{ family: 'class_001', consensus_start: 100, consensus_end: 140, recaller: { pooled: r(.18) } },
      { family: 'class_002', consensus_start: 300, consensus_end: 330, recaller: { pooled: r(.22) } }] },
  },
} as any;
const row = (key: string, fracA: number, fracB: number, q: number) => ({ key, label: key, kind: null, chrom: 'chr1', start: 0, end: 1, kA: 0, nA: 80, kB: 0, nB: 90,
  fracA, fracB, delta: fracA - fracB, deltaLo: null, deltaHi: null, log2or: null, log2orLo: null, log2orHi: null, p: q, q, strata: null, testable: true, reason: null });
const diffCalls = () => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).split('?')[0] === '/api/plots/differential');
const ds = (id: string, label: string) => ({ id, label, color: '#3b82f6' });

describe('Footprints class list: Δ and q per dataset', () => {
  let container: HTMLDivElement; let root: Root;
  beforeEach(() => {
    clearFindDeltaQCache();
    vi.mocked(fetchJson).mockReset().mockImplementation(async (url: string) => (url.split('?')[0] === '/api/plots/differential'
      ? { rows: [row('class_001', .18, .41, .0004), row('class_002', .22, .2, .7)] } : { jobs: [] }) as never);
    useHubWorkspaceFlagStore.setState({ enabled: true });
    container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
    useBrowserStore.setState({ footprintGroups: [], chrom: 'chr1' } as any);
    useConsensusViewStore.setState({ selections: [] } as any);
  });
  afterEach(() => { act(() => root.unmount()); container.remove(); });
  const render = async () => { await act(async () => root.render(<RecallerClassTable jobId="runDQ" catalog={catalog} datasetLabels={{ dsA: 'Embryo 2-4 h', dsB: 'Embryo 6-8 h' }} />)); };

  it('two datasets: a Δ · q column for the second, values from the Differential (A = it, B = the first)', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsB', 'Embryo 6-8 h')] } as any);
    await render();
    expect(diffCalls()).toHaveLength(1);
    // (the displayed read filters ride on the request: one population for every request of the computation)
    expect(String(diffCalls()[0][0])).toMatch(/[?&]min_footprints=.*[&]hide_uncalled=|[?&]hide_uncalled=.*[&]min_footprints=/);
    const [, init] = diffCalls()[0];
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.groups).toMatchObject({ A: { datasets: ['dsB'] }, B: { datasets: ['dsA'] } });
    expect(body.features.map((f: any) => f.key)).toEqual(['class_001', 'class_002']);
    expect(body.features[0].refs).toEqual([{ kind: 'fp-class', source: 'runDQ', id: 'class_001', dataset_id: 'dsA' }, { kind: 'fp-class', source: 'runDQ', id: 'class_001', dataset_id: 'dsB' }]);
    const heads = container.querySelectorAll('[data-testid="find-delta-q-head"]');
    expect(heads).toHaveLength(1);
    expect(heads[0].textContent).toContain('Embryo 6-8 h');
    expect(heads[0].getAttribute('title')).toMatch(/Δ: the change in share in Embryo 6-8 h against Embryo 2-4 h/);
    expect(heads[0].getAttribute('title')).toMatch(/q: the Differential engine's FDR-adjusted p/);
    const cells = [...container.querySelectorAll<HTMLElement>('[data-testid="find-delta-q"]')];
    expect(cells).toHaveLength(2);
    expect(cells[0].textContent).toContain('−23 pp');
    expect(cells[0].textContent).toContain('q <0.001');
    expect(Number(cells[0].dataset.delta)).toBeCloseTo(-.23, 12);
    expect(cells[1].textContent).toContain('+2 pp');
    expect(container.querySelector('[data-testid="recaller-delta-q-note"]')?.textContent).toMatch(/hub’s Differential/);
  });

  it('one dataset: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h')] } as any);
    await render();
    expect(container.querySelector('[data-testid="find-delta-q-head"]')).toBeNull();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(container.querySelector('[data-testid="recaller-delta-q-note"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });

  it('two open, the run on one of them: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsC', 'Other')] } as any);
    await render();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });

  it('a class missing from the answer settles to "—" (not a lasting "…")', async () => {
    vi.mocked(fetchJson).mockImplementation(async (url: string) => (url.split('?')[0] === '/api/plots/differential' ? { rows: [row('class_001', .18, .41, .0004)] } : { jobs: [] }) as never);
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsB', 'Embryo 6-8 h')] } as any);
    await render();
    const cells = [...container.querySelectorAll<HTMLElement>('[data-testid="find-delta-q"]')];
    expect(cells.map(c => c.textContent?.split(' q')[0])).toEqual(['−23 pp', '—']);
    expect(cells[1].getAttribute('title')).toMatch(/Not in the Differential/);
  });

  it('hub workspace off (3.1 layout): no columns and no request', async () => {
    useHubWorkspaceFlagStore.setState({ enabled: false });
    useBrowserStore.setState({ datasets: [ds('dsA', 'Embryo 2-4 h'), ds('dsB', 'Embryo 6-8 h')] } as any);
    await render();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });
});
