import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { executeBrowserAction } from './browserActions';
import { useBrowserStore } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { registerClusterRunner } from '../utils/clusterRunner';
import type { BrowserState } from '../stores/browserStore';

vi.mock('../utils/copilotAnchors', () => ({
  highlightForAction: vi.fn(async () => undefined),
  COPILOT_ANCHORS: {} as Record<string, unknown>,
}));

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

describe('Codex round 3 #9: typed Copilot clustering clusters the reads each panel shows', () => {
  beforeEach(() => {
    useBrowserStore.setState(useBrowserStore.getInitialState(), true);
    useReadActionsStore.setState({ excludedReadIds: {} });
    const base = { id: 'panel-ds1', contentType: 'dataset', datasetId: 'ds1', subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 };
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      datasets: [{ id: 'ds1', label: 'Dataset 1', available_layers: { tf: true, nuc: true } }],
      panels: [base, { ...base, id: 'copy', stateKey: 'copy' }],
      selectedDatasets: new Set<string>(['copy']),
      clusterAssignments: { copy: { r1: 0, r2: 1, r3: 0 } },
      clusterFocus: { copy: new Set([0]) },
      filteredReadIds: { copy: new Set(['r1', 'r2']) },
    } as unknown as Partial<BrowserState>);
    useReadActionsStore.setState({ excludedReadIds: { copy: new Set(['r9']) } });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    registerClusterRunner(null);
    useReadActionsStore.setState({ excludedReadIds: {} });
  });

  it('focus within the read filter, and the copy\'s hidden reads under its own key', async () => {
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.body) bodies.push(JSON.parse(String(init.body)));
      return ok({ results: {} });
    }));
    await executeBrowserAction({ type: 'api_call', method: 'POST', path: '/api/cluster_all',
      body: { peak_regions: [{ start: 1200, end: 1300 }] } } as never).catch(() => undefined);
    const sent = bodies.find(b => b.viewports || b.read_ids) as { viewports?: Array<{ result_key: string; read_ids?: string[] }>;
      exclude_read_ids_by_view?: Record<string, string[]>; exclude_read_ids?: Record<string, string[]> } | undefined;
    expect(sent).toBeTruthy();
    const view = sent!.viewports?.find(v => v.result_key === 'copy');
    expect(view?.read_ids).toEqual(['r1']);
    expect(sent!.exclude_read_ids_by_view?.copy).toEqual(['r9']);
  });
});
