/**
 * Δ and q on the NFR family cards (HUB_32 P5): one Δ · q column per non-reference dataset on every variant row, from
 * the hub's Differential over the run's variants; none and no request with one dataset open.
 */
import '../../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { useHubWorkspaceFlagStore } from '../../../features/plots/hubWorkspaceFlag';
import { clearFindDeltaQCache } from '../../../features/hub/findDeltaQ';
import { fetchJson } from '../../../api/sharedFetch';
import * as api from '../api';
import { NFR_RESULT } from './fixture';
import { LiveNfrCard, type CardCommon } from './NfrCard';
import { useNfrDeltaQ } from './nfrDeltaQ';

vi.mock('../../../api/sharedFetch', async importOriginal => ({ ...(await importOriginal<typeof import('../../../api/sharedFetch')>()), fetchJson: vi.fn() }));
vi.mock('../api', async importOriginal => ({ ...(await importOriginal<typeof import('../api')>()), getNfrOverview: vi.fn(() => new Promise(() => {})) }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const row = (key: string, delta: number, q: number) => ({ key, label: key, kind: null, chrom: 'chr19', start: 0, end: 1, kA: 0, nA: 500, kB: 0, nB: 500,
  fracA: .3, fracB: .3 - delta, delta, deltaLo: null, deltaHi: null, log2or: null, log2orLo: null, log2orHi: null, p: q, q, strata: null, testable: true, reason: null });
const diffCalls = () => vi.mocked(fetchJson).mock.calls.filter(c => String(c[0]).split('?')[0] === '/api/plots/differential');
const ds = (id: string, label: string) => ({ id, label, color: '#3b82f6' });

const RESULT2 = { ...NFR_RESULT, datasets: [...NFR_RESULT.datasets, { ...NFR_RESULT.datasets[0], dataset_id: 'ds2' }] };

function Card({ result = RESULT2 }: { result?: typeof NFR_RESULT }) {
  const deltaQ = useNfrDeltaQ('jobN', result);
  const common = { actions: {} as never, stateKeyMap: {}, datasetLabel: (id: string) => id, deltaQ } as CardCommon;
  return <LiveNfrCard nfr={NFR_RESULT.nfrs[0]} result={NFR_RESULT} jobId="jobN" starred={undefined} common={common} classesJoined={false} onPairs={() => {}} />;
}

describe('NFR cards: Δ and q per dataset', () => {
  let container: HTMLDivElement; let root: Root;
  beforeEach(() => {
    clearFindDeltaQCache();
    void api;
    vi.mocked(fetchJson).mockReset().mockImplementation(async (url: string) => (url.split('?')[0] === '/api/plots/differential'
      ? { rows: [row('N1:V1', .12, .002), row('N1:V2', -.03, .4), row('N1:V3', 0, .9)] } : {}) as never);
    useHubWorkspaceFlagStore.setState({ enabled: true });
    useBrowserStore.setState({ chrom: 'chr19', selectedFeatures: [], savedNfrVariants: [] } as any);
    container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
  });
  afterEach(() => { act(() => root.unmount()); container.remove(); });

  it('two datasets: each variant row has a Δ · q cell for the second dataset, from one Differential over the run', async () => {
    useBrowserStore.setState({ datasets: [ds('ds1', 'napa_ddda'), ds('ds2', 'napa_hia5')] } as any);
    await act(async () => root.render(<Card />));
    expect(diffCalls()).toHaveLength(1);
    const body = JSON.parse(String((diffCalls()[0][1] as RequestInit).body));
    expect(body.groups).toMatchObject({ A: { datasets: ['ds2'] }, B: { datasets: ['ds1'] } });
    expect(body.features.map((f: any) => f.key)).toEqual(['N1:V1', 'N1:V2', 'N1:V3']);
    expect(body.features[0].refs[0]).toMatchObject({ kind: 'nfr-variant', source: 'jobN', id: 'N1:V1' });
    const head = container.querySelector('[data-testid="find-delta-q-head"]')!;
    expect(head.textContent).toContain('napa_hia5');
    expect(head.getAttribute('title')).toMatch(/against napa_ddda/);
    const rows = [...container.querySelectorAll<HTMLElement>('[data-testid="nfr-variant-row"]')];
    expect(rows.map(r => r.querySelector('[data-testid="find-delta-q"]')?.textContent?.split(' q')[0])).toEqual(['+12 pp', '−3 pp', '0 pp']);
  });

  it('two open, the run on one of them: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('ds1', 'napa_ddda'), ds('ds2', 'napa_hia5')] } as any);
    await act(async () => root.render(<Card result={NFR_RESULT} />));
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });

  it('one dataset: no columns and no request', async () => {
    useBrowserStore.setState({ datasets: [ds('ds1', 'napa_ddda')] } as any);
    await act(async () => root.render(<Card />));
    expect(container.querySelectorAll('[data-testid="nfr-variant-row"]')).toHaveLength(3);
    expect(container.querySelector('[data-testid="find-delta-q-head"]')).toBeNull();
    expect(container.querySelector('[data-testid="find-delta-q"]')).toBeNull();
    expect(diffCalls()).toHaveLength(0);
  });
});
