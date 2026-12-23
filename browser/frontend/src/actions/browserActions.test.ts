import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { browserApiAllowed, canonicalApiPath, executeBrowserAction } from './browserActions';
import { useBrowserStore } from '../stores/browserStore';
import { registerClusterRunner, registerScanRunner } from '../utils/clusterRunner';
import type { BrowserState } from '../stores/browserStore';

const motifLoaderMock = vi.hoisted(() => ({
  addJasparMotifsByName: vi.fn(async (_names: string[]) => ({ success: true, message: 'Motif added', catalogEntryIds: [] as string[] })),
}));
vi.mock('../utils/motifLoader', () => motifLoaderMock);

vi.mock('../utils/copilotAnchors', () => ({
  highlightForAction: vi.fn(async () => undefined),
  // executeBrowserAction reads COPILOT_ANCHORS[type] to detect actions
  // marked manualOnly. Provide an empty registry so the lookup returns
  // undefined for every type and the executor falls through to its
  // normal dispatch.
  COPILOT_ANCHORS: {} as Record<string, unknown>,
}));

function okResponse(body: unknown = { success: true }): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

function resetStore() {
  useBrowserStore.setState(useBrowserStore.getInitialState(), true);
  useBrowserStore.setState({
    chrom: '2R',
    start: 1000,
    end: 2000,
    datasets: [{ id: 'ds1', label: 'Dataset 1', available_layers: { tf: true, nuc: true } }],
    panels: [{
      id: 'panel-ds1',
      contentType: 'dataset',
      datasetId: 'ds1',
      subTracks: [],
      collapsed: false,
      linkGroup: null,
      layoutRow: 0,
    }],
    selectedDatasets: new Set<string>(),
  } as Partial<BrowserState>);
}

describe('executeBrowserAction', () => {
  beforeEach(() => {
    resetStore();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('adds remote tracks using the backend query-param contract', async () => {
    const fetchMock = vi.fn(async () => okResponse({ success: true, track_index: 0, label: 'Example signal', render_mode: 'signal' }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({ catalog: [], compositeTracks: [] } as Partial<BrowserState>);

    const message = await executeBrowserAction({
      type: 'add_track_from_url',
      path: 'https://example.org/signal.bigWig',
      track_label: 'Example signal',
      render_mode: 'signal',
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/^\/api\/add_track\?/);
    const params = new URLSearchParams(String(url).split('?')[1]);
    expect(params.get('path')).toBe('https://example.org/signal.bigWig');
    expect(params.get('label')).toBe('Example signal');
    expect(params.get('render_mode')).toBe('signal');
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect((init as RequestInit).body).toBeUndefined();
    // Registered like the track browser does: a catalog entry and a cart row.
    expect(message).toBe('Added track https://example.org/signal.bigWig.');
    const st = useBrowserStore.getState();
    expect(st.catalog.map(e => [e.url, e.trackIndex])).toEqual([['https://example.org/signal.bigWig', 0]]);
    expect(st.compositeTracks).toHaveLength(1);
  });

  it('blocks local file paths in high-level add-track actions', async () => {
    const fetchMock = vi.fn(async () => okResponse());
    vi.stubGlobal('fetch', fetchMock);

    const message = await executeBrowserAction({
      type: 'add_track_from_url',
      path: '/Users/me/private.bigWig',
    });

    expect(message).toContain('blocked');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('removes tracks through DELETE /api/tracks/{track_idx}', async () => {
    const fetchMock = vi.fn(async () => okResponse());
    vi.stubGlobal('fetch', fetchMock);

    await executeBrowserAction({ type: 'remove_track', track_index: 5 });

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/tracks/5',
      expect.objectContaining({ method: 'DELETE', credentials: 'include' }),
    );
  });

  it('removing a track shifts filters and drops its catalog entry', async () => {
    const fetchMock = vi.fn(async (url: string) => (String(url) === '/api/tracks'
      ? okResponse({ tracks: [{ path: 'https://x/a.bb' }, { path: 'https://x/b.bb' }] })
      : okResponse()));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      trackFilters: { 0: ['CTCF'], 1: ['REST'] },
      catalog: [{ id: 'a', source: 'online', kind: 'bigbed', label: 'A', url: 'https://x/a.bb', loaded: true, trackIndex: 0, addedAt: 0 }],
      compositeTracks: [],
    } as unknown as Partial<BrowserState>);

    await executeBrowserAction({ type: 'remove_track', track_index: 0 });

    const st = useBrowserStore.getState();
    expect(st.trackFilters).toEqual({ 0: ['REST'] });
    expect(st.catalog.find(e => e.id === 'a')?.trackIndex).toBeUndefined();
  });

  it('a Copilot track filter lands in the browser\'s filters too', async () => {
    const fetchMock = vi.fn(async () => okResponse({ success: true, filter_names: ['CTCF'] }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({ trackFilters: {} } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'set_track_filter', track_index: 2, filter_names: ['CTCF'] });

    expect(useBrowserStore.getState().trackFilters).toEqual({ 2: ['CTCF'] });
    expect(fetchMock).toHaveBeenCalledWith('/api/tracks/2/filter', expect.objectContaining({ method: 'POST' }));
  });

  it('selects reads in a cluster through the real selection slice API', async () => {
    useBrowserStore.setState({
      clusterAssignments: { ds1: { read_a: 1, read_b: 2, read_c: 1 } },
    } as Partial<BrowserState>);

    await executeBrowserAction({
      type: 'select_cluster_reads',
      dataset_id: 'ds1',
      cluster_id: 1,
    });

    expect(Array.from(useBrowserStore.getState().selectedReadIds.ds1).sort()).toEqual(['read_a', 'read_c']);
  });

  it('selects the nearest peak with the cluster mode shown in the toolbar', async () => {
    const ruleId = useBrowserStore.getState().peakRules[0].id;
    useBrowserStore.getState().setPeaksByRule(ruleId, [
      { start: 1200, end: 1300, index: 0, layer: 0 },
    ]);
    useBrowserStore.setState({
      clusterPeakMode: 'tf',
      selectedPeaks: new Set([99]),
      peakModes: { 99: 'nuc' },
    } as Partial<BrowserState>);

    await executeBrowserAction({
      type: 'select_peak_at',
      chrom: '2R',
      position: 1250,
      tolerance_bp: 100,
    });

    expect([...useBrowserStore.getState().selectedPeaks]).toEqual([0]);
    expect(useBrowserStore.getState().peakModes).toEqual({ 0: 'tf' });
  });

  it('clears peak modes together with selected peaks', async () => {
    useBrowserStore.setState({
      selectedPeaks: new Set([0]),
      peakModes: { 0: 'tf' },
      clusterAssignments: { ds1: { read_a: 0 } },
    } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'clear_selected_peaks' });

    expect(useBrowserStore.getState().selectedPeaks.size).toBe(0);
    expect(useBrowserStore.getState().peakModes).toEqual({});
    expect(useBrowserStore.getState().clusterAssignments).toEqual({});
  });

  it('dissolves clusters through the same endpoint contract as the cluster panel', async () => {
    const fetchMock = vi.fn(async () => okResponse({
      results: {
        ds1: { assignments: { read_a: 2, read_b: 2 } },
      },
    }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      clusterAssignments: { ds1: { read_a: 1, read_b: 2 } },
      clusterPeakRegions: [{ start: 1100, end: 1200, mode: 'tf' }],
      clusterOrder: { ds1: [1, 2] },
      clusterFocus: { ds1: new Set([1]) },
      dynamicClustering: true,
    } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'dissolve_cluster', cluster_id: 1 });
    // The reassignment model still had cluster 1: left on, a pan would bring it back.
    expect(useBrowserStore.getState().dynamicClustering).toBe(false);

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/api/dissolve_cluster?');
    const params = new URLSearchParams(String(url).split('?')[1]);
    expect(params.get('chrom')).toBe('2R');
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.current_assignments).toEqual({ ds1: { read_a: 1, read_b: 2 } });
    expect(body.peak_regions).toEqual([{ start: 1100, end: 1200, mode: 'tf' }]);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ read_a: 2, read_b: 2 });
    expect(useBrowserStore.getState().clusterOrder.ds1).toEqual([2]);
    expect(useBrowserStore.getState().clusterFocus.ds1).toBeNull();
  });

  it('auto-culls clusters and writes returned assignments back to state', async () => {
    const fetchMock = vi.fn(async () => okResponse({
      results: {
        ds1: { assignments: { read_a: 2, read_b: 2 } },
      },
      dissolved: [{ cluster: 1, count: 1, reason: 'small' }],
    }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      clusterAssignments: { ds1: { read_a: 1, read_b: 2 } },
      clusterPeakRegions: [{ start: 1100, end: 1200, mode: 'tf' }],
      clusterOrder: { ds1: [1, 2] },
      clusterFocus: { ds1: new Set([1]) },
      dynamicClustering: true,
    } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'auto_cull_clusters', min_fraction: 0.1, max_cosine_similarity: 0.9 });
    expect(useBrowserStore.getState().dynamicClustering).toBe(false);

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/api/auto_cull_clusters?');
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.min_fraction).toBe(0.1);
    expect(body.max_cosine_similarity).toBe(0.9);
    expect(body.peak_regions).toEqual([{ start: 1100, end: 1200, mode: 'tf' }]);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ read_a: 2, read_b: 2 });
    expect(useBrowserStore.getState().clusterOrder.ds1).toEqual([2]);
  });

  // stab3: merges rank molecule metric columns against the fit's cohort (the store's), as the Clusters panel sends it.
  it.each(['dissolve_cluster', 'auto_cull_clusters'])('%s sends the fit\'s metric cohort', async (type) => {
    const cohort = { 'nuc.nrl': { values: [180, 190, 200, 210], counts: [1, 1, 1, 1] } };
    const fetchMock = vi.fn(async () => okResponse({
      results: { ds1: { assignments: { read_a: 2, read_b: 2 } } },
      dissolved: [{ cluster: 1, count: 1, reason: 'x' }],
    }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      clusterAssignments: { ds1: { read_a: 1, read_b: 2 } },
      clusterPeakRegions: [{ start: 1100, end: 1200, mode: 'cluster_rule:m' }],
      clusterMetricCohort: cohort,
    } as Partial<BrowserState>);
    await executeBrowserAction({ type, cluster_id: 1 });
    const body = JSON.parse(String((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].body));
    expect(body.cluster_metric_cohort).toEqual(cohort);
  });

  it('a Copilot clustering without a reassignment model replaces an earlier fit\'s metric cohort', async () => {
    const stale = { 'nuc.nrl': { values: [100, 300], counts: [1, 1] } };
    const fitted = { 'nuc.nrl': { values: [180, 190, 200, 210], counts: [1, 1, 1, 1] } };
    useBrowserStore.setState({
      clusterMethod: 'kmeans', clusterPreparationCount: null, clusterMetricCohort: stale, clusterAssignments: { ds1: { read_a: 1, read_b: 1 } },
    } as Partial<BrowserState>);
    useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'All reads' });
    const root = useBrowserStore.getState().activeClusterTreeNodeId!;
    const node = () => useBrowserStore.getState().clusterTreeNodes[root] as { metricCohort?: unknown };
    expect(node().metricCohort).toEqual(stale);
    const replies = [
      { results: { ds1: { assignments: { read_a: 0, read_b: 1 } } }, cluster_metric_cohort: fitted },
      { results: { ds1: { assignments: { read_a: 1, read_b: 0 } } } },
    ];
    const fetchMock = vi.fn(async () => okResponse(replies.shift()));
    vi.stubGlobal('fetch', fetchMock);
    const call = { type: 'api_call', method: 'POST', path: '/api/cluster_all',
      body: { method: 'kmeans', peak_regions: [{ start: 1100, end: 1200, mode: 'cluster_rule:m' }] } } as const;
    await executeBrowserAction(call);
    expect(String((fetchMock.mock.calls[0] as unknown as [string])[0])).toContain('/api/cluster_all');
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ read_a: 0, read_b: 1 });
    expect(useBrowserStore.getState().clusterMetricCohort).toEqual(fitted);
    expect(node().metricCohort).toEqual(fitted);
    // A fit without a metric column: no cohort, so none is sent with merges (not the earlier one).
    await executeBrowserAction(call);
    expect(useBrowserStore.getState().clusterMetricCohort).toEqual({});
    expect(node().metricCohort).toEqual({});
  });

  it('applies sort rules with scope windows and term payloads', async () => {
    const fetchMock = vi.fn(async () => okResponse({
      results: {
        ds1: { cluster_order: [1, 0], read_sort_order: ['read_c', 'read_a'] },
      },
    }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      analysisSortRules: [{
        id: 'sort1',
        name: 'TF count',
        enabled: true,
        scope: { kind: 'currentWindow' },
        terms: [{ id: 'term1', source: 'layer', layer: 'tf', sizeMin: 20, sizeMax: 80 }],
        metric: 'count',
        descending: true,
      }],
    } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'apply_sort_rule', rule_name: 'TF count' });

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/api/sort_reads?');
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.sort_by).toBe('rule');
    expect(body.rule).toMatchObject({ size_min: 20, size_max: 80 });
    expect(body.selected_peak_windows).toEqual([[1000, 2000]]);
    expect(body.layer).toBe('tf');
    expect(useBrowserStore.getState().clusterOrder.ds1).toEqual([1, 0]);
    expect(useBrowserStore.getState().readSortOrder.ds1).toEqual(['read_c', 'read_a']);
  });

  it('applies and pins analysis filter rules through the filter endpoint', async () => {
    const fetchMock = vi.fn(async () => okResponse({
      results: {
        ds1: { read_ids: ['read_a', 'read_c'], total: 3, filtered: 2 },
      },
    }));
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      analysisFilterRules: [{
        id: 'filter1',
        name: 'TF present',
        enabled: true,
        scope: { kind: 'currentWindow' },
        terms: [{ id: 'term1', source: 'layer', layer: 'tf', sizeMin: 20, sizeMax: 80 }],
        metric: 'count',
        operator: 'gte',
        threshold: 1,
      }],
    } as Partial<BrowserState>);

    await executeBrowserAction({ type: 'apply_filter_rule', rule_name: 'TF present' });

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/api/filter_by_analysis_rule?');
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.metric).toBe('count');
    expect(body.rule).toMatchObject({ size_min: 20, size_max: 80 });
    expect(body.scope_windows).toEqual([[1000, 2000]]);
    expect(body.layer).toBe('tf');
    expect(Array.from(useBrowserStore.getState().filteredReadIds.ds1 ?? []).sort()).toEqual(['read_a', 'read_c']);
    expect(useBrowserStore.getState().readFilterSources.ds1?.label).toBe('Rules > TF present');
  });
});

describe('rule sort/filter results go only where they apply', () => {
  beforeEach(() => {
    resetStore();
    useBrowserStore.setState({
      analysisFilterRules: [{
        id: 'filter1', name: 'TF present', enabled: true, scope: { kind: 'currentWindow' },
        terms: [{ id: 'term1', source: 'layer', layer: 'tf', sizeMin: 20, sizeMax: 80 }],
        metric: 'count', operator: 'gte', threshold: 1,
      }],
    } as Partial<BrowserState>);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('a copy at another locus keeps its own filter (the request covered the main view)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => okResponse({ results: { ds1: { read_ids: ['read_a'] } } })));
    useBrowserStore.setState({
      panels: [
        ...useBrowserStore.getState().panels,
        { id: 'copy', contentType: 'dataset', datasetId: 'ds1', stateKey: 'copy', subTracks: [], collapsed: false,
          linkGroup: null, layoutRow: 0, viewportOverride: { chrom: '3L', start: 5000, end: 6000 } },
      ],
    } as Partial<BrowserState>);
    await executeBrowserAction({ type: 'apply_filter_rule', rule_name: 'TF present' });
    expect(Array.from(useBrowserStore.getState().filteredReadIds.ds1 ?? [])).toEqual(['read_a']);
    expect(useBrowserStore.getState().filteredReadIds.copy).toBeUndefined();
  });

  it('a result that arrives after the view moved is not applied', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      useBrowserStore.setState({ chrom: '3R', start: 1, end: 500 } as Partial<BrowserState>);  // navigated meanwhile
      return okResponse({ results: { ds1: { read_ids: ['read_a'] } } });
    }));
    const message = await executeBrowserAction({ type: 'apply_filter_rule', rule_name: 'TF present' });
    expect(message).toMatch(/view moved/);
    expect(useBrowserStore.getState().filteredReadIds.ds1).toBeUndefined();
  });

  it('a copy navigated elsewhere while the request ran does not take the result', async () => {
    useBrowserStore.setState({
      panels: [
        ...useBrowserStore.getState().panels,
        { id: 'copy', contentType: 'dataset', datasetId: 'ds1', stateKey: 'copy', subTracks: [], collapsed: false,
          linkGroup: null, layoutRow: 0 },
      ],
    } as Partial<BrowserState>);
    vi.stubGlobal('fetch', vi.fn(async () => {
      useBrowserStore.setState(s => ({
        panels: s.panels.map(p => p.id === 'copy' ? { ...p, viewportOverride: { chrom: '3L', start: 5000, end: 6000 } } : p),
      }));
      return okResponse({ results: { ds1: { read_ids: ['read_a'] } } });
    }));
    await executeBrowserAction({ type: 'apply_filter_rule', rule_name: 'TF present' });
    expect(Array.from(useBrowserStore.getState().filteredReadIds.ds1 ?? [])).toEqual(['read_a']);
    expect(useBrowserStore.getState().filteredReadIds.copy).toBeUndefined();
  });
});

describe('panel actions: strands, copies, top loci', () => {
  beforeEach(() => {
    resetStore();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const daf = () => useBrowserStore.setState({
    datasets: [{ id: 'ds1', label: 'DAF', available_layers: { deam: true } }],
  } as Partial<BrowserState>);

  it('shows one strand, both again, and splits into CT | GA', async () => {
    daf();
    expect(await executeBrowserAction({ type: 'set_panel_strand', strand: 'GA' })).toMatch(/GA-strand/);
    expect(useBrowserStore.getState().panels[0].strand).toBe('GA');
    await executeBrowserAction({ type: 'set_panel_strand', strand: 'both' });
    expect(useBrowserStore.getState().panels[0].strand).toBeUndefined();
    await executeBrowserAction({ type: 'split_panel_by_strand' });
    expect(useBrowserStore.getState().panels.map(p => p.strand)).toEqual(['CT', 'GA']);
  });

  it('strand actions need a DAF-seq panel', async () => {
    expect(await executeBrowserAction({ type: 'set_panel_strand', strand: 'CT' })).toMatch(/No DAF-seq panel/);
    expect(useBrowserStore.getState().panels[0].strand).toBeUndefined();
  });

  it('opens a linked copy, or an unlinked one at a location, and unlinks copies', async () => {
    await executeBrowserAction({ type: 'open_panel_copy' });
    let panels = useBrowserStore.getState().panels;
    expect(panels).toHaveLength(2);
    expect(panels[1].siteLocked).toBe(true);
    expect(panels[1].viewportOverride).toEqual({ chrom: '2R', start: 1000, end: 2000 });

    await executeBrowserAction({ type: 'open_panel_copy', chrom: '3L', start: 5000, end: 9000 });
    panels = useBrowserStore.getState().panels;
    const placed = panels.find(p => p.viewportOverride?.chrom === '3L')!;
    expect(placed.siteLocked).toBe(false);
    expect(placed.viewportOverride).toEqual({ chrom: '3L', start: 5000, end: 9000 });

    // "Unlink it" means the copy just opened, not every copy.
    await executeBrowserAction({ type: 'set_panel_linked', linked: true });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.viewportOverride?.chrom === '3L')!.siteLocked).toBe(true);
    const before = new Set(useBrowserStore.getState().panels.map(p => p.id));
    await executeBrowserAction({ type: 'open_panel_copy' });
    const newest = useBrowserStore.getState().panels.find(p => !before.has(p.id))!;
    await executeBrowserAction({ type: 'set_panel_linked', linked: false });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.id === newest.id)!.siteLocked).toBe(false);
    expect(panels.filter(p => p.viewportOverride && p.id !== newest.id).every(p => p.siteLocked)).toBe(true);
  });

  it('"unlink it" after copying a selected copy means the new copy, until the selection changes', async () => {
    await executeBrowserAction({ type: 'open_panel_copy' });
    const first = useBrowserStore.getState().panels.find(p => p.viewportOverride)!;
    useBrowserStore.setState({ selectedDatasets: new Set([first.id]) });
    const before = new Set(useBrowserStore.getState().panels.map(p => p.id));
    await executeBrowserAction({ type: 'open_panel_copy' });
    const second = useBrowserStore.getState().panels.find(p => !before.has(p.id))!;
    await executeBrowserAction({ type: 'set_panel_linked', linked: false });
    let panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.id === second.id)!.siteLocked).toBe(false);
    expect(panels.find(p => p.id === first.id)!.siteLocked).toBe(true);
    useBrowserStore.setState({ selectedDatasets: new Set([first.id]) });  // the user picks the first again
    await executeBrowserAction({ type: 'set_panel_linked', linked: false });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.id === first.id)!.siteLocked).toBe(false);
  });

  it('link/unlink without copies says how to make one', async () => {
    expect(await executeBrowserAction({ type: 'set_panel_linked', linked: false })).toMatch(/add one with \+/);
  });

  it('goes to the next best-covered locus', async () => {
    const fetchMock = vi.fn(async () => okResponse({ success: true, windows: [
      { chrom: '2L', start: 100, end: 1100, depth: 400 },
      { chrom: '3R', start: 200, end: 1200, depth: 50 },
    ] }));
    vi.stubGlobal('fetch', fetchMock);
    const message = await executeBrowserAction({ type: 'go_to_top_locus' });
    expect(message).toMatch(/Locus 1 of 2/);
    const st = useBrowserStore.getState();
    expect([st.chrom, st.start, st.end]).toEqual(['2L', 100, 1100]);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/reads\/top_windows\?span=1000/);
  });
});

describe('Copilot api_call guard (parity with the backend)', () => {
  it('refuses paths fetch or the server could rewrite', () => {
    for (const path of ['/api/x/../quit', '/api/./diagnose_bam', '/api/%2e%2e/quit', '/api/quit#x', '/api//quit', '/api\\quit']) {
      expect(canonicalApiPath(path)).toBeNull();
      expect(browserApiAllowed('POST', path).allowed).toBe(false);
    }
    expect(canonicalApiPath('/api/genes?chrom=chr2L')).toBe('/api/genes');
  });

  it('blocks file routes and path-like keys, allows plain calls', () => {
    expect(browserApiAllowed('GET', '/api/files/list').allowed).toBe(false);
    expect(browserApiAllowed('POST', '/api/dafc/load?cool_file=a.cool').allowed).toBe(false);
    expect(browserApiAllowed('POST', '/api/primer_config?blast_db_path=/db').allowed).toBe(false);
    expect(browserApiAllowed('POST', '/api/footprint/analyze', { session_dir: 'x' }).allowed).toBe(false);
    expect(browserApiAllowed('POST', '/api/primer_config', { target_tm: 60 }).allowed).toBe(true);
    expect(browserApiAllowed('GET', '/api/jupyter/region').allowed).toBe(true);
    expect(browserApiAllowed('POST', '/api/reference_pairs', [{ fasta: '/etc/shadow' }]).allowed).toBe(false);
    expect(browserApiAllowed('GET', '/api/reference_pairs').allowed).toBe(true);
    expect(browserApiAllowed('POST', '/api/datasets/add_grouped').allowed).toBe(false);
  });
});

describe('actions the review found missing or wrong', () => {
  beforeEach(() => resetStore());
  afterEach(() => vi.unstubAllGlobals());

  it('sets the accessibility (percent → fraction) and subnucleosomal thresholds', async () => {
    await executeBrowserAction({ type: 'set_accessibility_threshold', value: 60 });
    await executeBrowserAction({ type: 'set_subnucleosomal_threshold', value: 110 });
    const st = useBrowserStore.getState();
    expect(st.accessibilityThreshold).toBeCloseTo(0.6);
    expect(st.subnucleosomalThreshold).toBe(110);
  });

  it('navigates to a gene from an agent tool call', async () => {
    const fetchMock = vi.fn(async () => okResponse({ found: true, chrom: '3R', start: 10_000, end: 12_000, gene_name: 'ftz' }));
    vi.stubGlobal('fetch', fetchMock);
    const message = await executeBrowserAction({ type: 'navigate_gene', gene: 'ftz' });
    const st = useBrowserStore.getState();
    expect([st.chrom, st.start, st.end]).toEqual(['3R', 5_000, 17_000]);
    expect(message).toMatch(/ftz/);
  });

  it('designs 4C primers at the 4C endpoint and says when none were found', async () => {
    const fetchMock = vi.fn(async () => okResponse({ success: false, message: 'no viewpoint' }));
    vi.stubGlobal('fetch', fetchMock);
    const message = await executeBrowserAction({ type: 'design_primers_for_region', mode: '4c', chrom: '2R', start: 100, end: 200 });
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/design_4c_primers/);
    expect(message).toMatch(/no primers/);
    const manual = await executeBrowserAction({ type: 'design_primers_for_region', mode: 'dafc', chrom: '2R', start: 100, end: 200 });
    expect(manual).toMatch(/Manual step/);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('puts designed primer pairs into the Primers panel', async () => {
    const pair = { fwd_seq: 'ACGT', rev_seq: 'TTGA', fwd_start: 90, rev_end: 210 };
    vi.stubGlobal('fetch', vi.fn(async () => okResponse({ success: true, pairs: [pair, { ...pair, fwd_seq: 'GGCC' }] })));
    const message = await executeBrowserAction({ type: 'design_primers_for_region', chrom: '2R', start: 100, end: 200 });
    const primer = useBrowserStore.getState().primer;
    expect(primer.designResults.map(p => p.fwd_seq)).toEqual(['ACGT', 'GGCC']);
    expect(primer.pair).toMatchObject({ fwd_seq: 'ACGT', designChrom: '2R', designTargetStart: 100, designTargetEnd: 200 });
    expect(message).toMatch(/Designed 2 standard primer pairs/);
  });

  it('adds a capture region named and padded like one from the Capture panel', async () => {
    useBrowserStore.setState({ captureRegions: [], capturePadding: 250 } as Partial<BrowserState>);
    await executeBrowserAction({ type: 'add_capture_region', chrom: '2R', start: 100, end: 900, region_label: 'eve_enhancer' });
    await executeBrowserAction({ type: 'add_capture_region', chrom: '2R', start: 1000, end: 1900 });
    const regions = useBrowserStore.getState().captureRegions;
    expect(regions.map(r => [r.name, r.padding, r.source])).toEqual([
      ['eve_enhancer', 250, 'custom'],
      ['region_2', 250, 'custom'],
    ]);
  });

  it('merges clusters per panel, leaving an independently clustered copy alone', async () => {
    const st = useBrowserStore.getState();
    const base = st.panels[0];
    useBrowserStore.setState({
      panels: [base, { ...base, id: 'copy', stateKey: 'copy' }],
      clusterAssignments: { [base.stateKey ?? base.datasetId!]: { r1: 0, r2: 1 }, copy: { r1: 5, r2: 5 } },
      clusterPeakRegions: [{ start: 1100, end: 1200 }],
    } as Partial<BrowserState>);
    const bodies: unknown[] = [];
    const fetchMock = vi.fn(async (_url: unknown, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}'));
      bodies.push(body);
      const [dsId] = Object.keys(body.current_assignments ?? {});
      const merged = Object.fromEntries(Object.keys(body.current_assignments[dsId]).map(k => [k, 9]));
      return okResponse({ results: { [dsId]: { assignments: merged } }, dissolved: [{ cluster: 1, count: 1, reason: 'x' }] });
    });
    vi.stubGlobal('fetch', fetchMock);
    await executeBrowserAction({ type: 'auto_cull_clusters' });
    const after = useBrowserStore.getState().clusterAssignments;
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // Each panel got back what it sent, not the other's result.
    expect(Object.values(after.copy ?? {})).toEqual([9, 9]);
    expect(bodies.map(b => Object.values((b as { current_assignments: Record<string, Record<string, number>> }).current_assignments)[0])).toEqual(
      [{ r1: 0, r2: 1 }, { r1: 5, r2: 5 }]);
  });

  // fb-n6-integ (Codex): Copilot's merge and delete sent the main reference for
  // a panel on another assembly at the same coordinates (no panel_genome), and
  // every clustering peak. They send what the Clusters panel's buttons send.
  it.each(['auto_cull_clusters', 'dissolve_cluster'])('%s sends a panel on another assembly its reference and peaks', async (type) => {
    const base = useBrowserStore.getState().panels[0];
    useBrowserStore.setState({
      panels: [{ ...base, genome: 'dm6', viewportOverride: { chrom: '2R', start: 1000, end: 2000 } }],
      clusterAssignments: { ds1: { r1: 0, r2: 1 } },
      clusterOrder: { ds1: [0, 1] },
      clusterPeakRegions: [
        { start: 1100, end: 1200, mode: 'nuc', chrom: '2R', genome: 'dm6' },
        // Another run's peak on the main reference: not this panel's.
        { start: 1300, end: 1400, mode: 'nuc', chrom: '2R', genome: 'hg38' },
      ],
    } as Partial<BrowserState>);
    const fetchMock = vi.fn(async () => okResponse({
      results: { ds1: { assignments: { r1: 0, r2: 0 } } },
      dissolved: [{ cluster: 1, count: 1, reason: 'x' }],
    }));
    vi.stubGlobal('fetch', fetchMock);
    await executeBrowserAction({ type, cluster_id: 1 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const params = new URLSearchParams(String(url).split('?')[1]);
    expect(params.get('panel_genome')).toBe('dm6');
    expect([params.get('chrom'), params.get('start'), params.get('end')]).toEqual(['2R', '1000', '2000']);
    expect(JSON.parse(String(init.body)).peak_regions).toEqual([{ start: 1100, end: 1200, mode: 'nuc' }]);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 0, r2: 0 });
  });

  it('auto_cull_clusters merges a clustered panel at a locus of its own there', async () => {
    const base = useBrowserStore.getState().panels[0];
    useBrowserStore.setState({
      navigationMode: 'perPanel',
      panels: [{ ...base, navOwn: true, viewportOverride: { chrom: '2R', start: 5000, end: 6000 } }],
      clusterAssignments: { ds1: { r1: 0, r2: 1 } },
      clusterPeakRegions: [{ start: 5100, end: 5200, mode: 'nuc', chrom: '2R' }],
    } as Partial<BrowserState>);
    const fetchMock = vi.fn(async () => okResponse({
      results: { ds1: { assignments: { r1: 0, r2: 0 } } },
      dissolved: [{ cluster: 1, count: 1, reason: 'x' }],
    }));
    vi.stubGlobal('fetch', fetchMock);
    await executeBrowserAction({ type: 'auto_cull_clusters' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const params = new URLSearchParams(String((fetchMock.mock.calls[0] as unknown as [string])[0]).split('?')[1]);
    expect([params.get('chrom'), params.get('start'), params.get('end')]).toEqual(['2R', '5000', '6000']);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 0, r2: 0 });
  });

  it('clearing filters includes panel copies (their own state keys)', async () => {
    const base = useBrowserStore.getState().panels[0];
    const baseKey = base.stateKey ?? base.datasetId!;
    useBrowserStore.setState({
      panels: [base, { ...base, id: 'copy', stateKey: 'copy' }],
      filteredReadIds: { [baseKey]: new Set(['a']), copy: new Set(['b']) },
    } as Partial<BrowserState>);
    const message = await executeBrowserAction({ type: 'clear_filter', dataset_id: base.datasetId! });
    const filters = useBrowserStore.getState().filteredReadIds;
    expect(filters[baseKey] ?? null).toBeNull();
    expect(filters.copy ?? null).toBeNull();
    expect(message).toMatch(/2 panels/);
  });

  it('loading motifs completes before the next action, and a failure fails the step', async () => {
    let resolveLoad: (() => void) | null = null;
    motifLoaderMock.addJasparMotifsByName.mockImplementationOnce(() => new Promise(resolve => {
      resolveLoad = () => {
        useBrowserStore.setState({ orthogonalTracks: [{ index: 3, label: 'CTCF', category: 'motif' }] } as never);
        resolve({ success: true, message: 'Motif added', catalogEntryIds: [] });
      };
    }));
    let done = false;
    const pending = executeBrowserAction({ type: 'load_jaspar_motifs', names: ['CTCF'] }).then(() => { done = true; });
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(done).toBe(false);
    resolveLoad!();
    await pending;
    expect(done).toBe(true);

    motifLoaderMock.addJasparMotifsByName.mockResolvedValueOnce({ success: false, message: 'No JASPAR motif named XYZ', catalogEntryIds: [] });
    await expect(executeBrowserAction({ type: 'load_jaspar_motifs', names: ['XYZ'] })).rejects.toThrow(/XYZ/);
  });
});

describe('cluster actions act on the panels they mean', () => {
  beforeEach(() => {
    resetStore();
    const base = useBrowserStore.getState().panels[0];
    useBrowserStore.setState({
      panels: [base, { ...base, id: 'copy', stateKey: 'copy' }],
      clusterAssignments: { ds1: { r1: 0, r2: 1 }, copy: { r1: 2, r2: 2, r3: 1 } },
      clusterOrder: { ds1: [0, 1], copy: [1, 2] },
    } as Partial<BrowserState>);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    registerClusterRunner(null);
  });

  it('focus, hide, select reads and select clusters go to the selected copy', async () => {
    useBrowserStore.setState({ selectedDatasets: new Set(['copy']) } as Partial<BrowserState>);
    await executeBrowserAction({ type: 'focus_cluster', cluster_id: 2 });
    await executeBrowserAction({ type: 'hide_cluster', cluster_id: 1 });
    await executeBrowserAction({ type: 'select_cluster_reads', cluster_id: 2 });
    await executeBrowserAction({ type: 'set_cluster_selection', cluster_ids: [2] });
    const st = useBrowserStore.getState();
    expect(Array.from(st.clusterFocus.copy ?? [])).toEqual([2]);
    expect(st.clusterFocus.ds1 ?? null).toBeNull();
    // Hiding leaves the order alone (cluster 1 was already hidden by the focus).
    expect(st.clusterOrder.copy).toEqual([1, 2]);
    expect(st.clusterOrder.ds1).toEqual([0, 1]);
    expect(Array.from(st.selectedReadIds.copy ?? []).sort()).toEqual(['r1', 'r2']);
    expect(st.selectedReadIds.ds1).toBeUndefined();
    expect(Array.from(st.selectedClusters.copy ?? [])).toEqual([2]);
    expect(st.selectedClusters.ds1).toBeUndefined();
  });

  it('without a selection, the dataset named (or the first) is used as before', async () => {
    await executeBrowserAction({ type: 'focus_cluster', cluster_id: 1, dataset_id: 'ds1' });
    expect(Array.from(useBrowserStore.getState().clusterFocus.ds1 ?? [])).toEqual([1]);
    expect(useBrowserStore.getState().clusterFocus.copy ?? null).toBeNull();
  });

  it('applying a cluster rule and subclustering finish only when clustering has', async () => {
    useBrowserStore.setState({
      clusterFeatureRules: [{ id: 'r1', name: 'Promoter', enabled: true, scope: { kind: 'currentWindow' }, terms: [] }],
    } as unknown as Partial<BrowserState>);
    let runs = 0;
    registerClusterRunner(async () => {
      await new Promise(resolve => setTimeout(resolve, 20));
      runs += 1;
      useBrowserStore.getState().setClusterAssignments('ds1', { r1: 7 });
    });
    await executeBrowserAction({ type: 'apply_cluster_rule', rule_name: 'Promoter' });
    expect(runs).toBe(1);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 7 });
    await executeBrowserAction({ type: 'subcluster_clusters', cluster_ids: [7] });
    expect(runs).toBe(2);
    expect(Array.from(useBrowserStore.getState().selectedClusters.ds1 ?? [])).toEqual([7]);
  });

  it('clustering by saved footprints leaves a copy at another locus alone', async () => {
    const base = useBrowserStore.getState().panels[0];
    useBrowserStore.setState({
      panels: [base, { ...base, id: 'copy', stateKey: 'copy', viewportOverride: { chrom: '3L', start: 5000, end: 6000 } }],
      footprintGroups: [{
        id: 'g1', name: 'A', color: '#f00', enabled: true, sourceIndex: -1,
        referenceAbsStart: 1100, referenceAbsEnd: 1150, referenceChrom: '2R', sizeMin: 10, sizeMax: 60,
      }],
    } as unknown as Partial<BrowserState>);
    vi.stubGlobal('fetch', vi.fn(async () => okResponse({
      co_occupancy: { ds1: { per_group: [{ ids_with: ['r1'], ids_without: ['r2'] }] } },
    })));
    const message = await executeBrowserAction({ type: 'cluster_by_saved_footprints' });
    expect(message).toMatch(/Clustered 2 reads/);
    const after = useBrowserStore.getState().clusterAssignments;
    expect(Object.keys(after.ds1 ?? {}).sort()).toEqual(['r1', 'r2']);
    expect(after.copy).toEqual({ r1: 2, r2: 2, r3: 1 });
  });

  it('subclustering a named dataset runs on its panel, then restores the selection', async () => {
    useBrowserStore.setState({ selectedDatasets: new Set(['copy']) } as Partial<BrowserState>);
    const ranOn: string[][] = [];
    registerClusterRunner(async () => { ranOn.push([...useBrowserStore.getState().selectedDatasets]); });
    const ds1Panel = useBrowserStore.getState().panels[0].id;
    await executeBrowserAction({ type: 'subcluster_clusters', cluster_ids: [1], dataset_id: 'ds1' });
    // 'copy' shows ds1 too but is its own state; the named dataset's selected panel is the copy.
    expect(ranOn).toEqual([['copy']]);
    useBrowserStore.setState({ selectedDatasets: new Set<string>() } as Partial<BrowserState>);
    ranOn.length = 0;
    await executeBrowserAction({ type: 'subcluster_clusters', cluster_ids: [1], dataset_id: 'ds1' });
    expect(ranOn).toEqual([[ds1Panel]]);
    expect(useBrowserStore.getState().selectedDatasets.size).toBe(0);
  });

  it('hide_cluster hides a cluster the way the Clusters panel does, keeping the last one', async () => {
    await executeBrowserAction({ type: 'hide_cluster', cluster_id: 1, dataset_id: 'ds1' });
    let st = useBrowserStore.getState();
    expect(Array.from(st.clusterFocus.ds1 ?? [])).toEqual([0]);
    expect(st.clusterOrder.ds1).toEqual([0, 1]);
    const message = await executeBrowserAction({ type: 'hide_cluster', cluster_id: 0, dataset_id: 'ds1' });
    st = useBrowserStore.getState();
    expect(message).toMatch(/last visible cluster stays/);
    expect(Array.from(st.clusterFocus.ds1 ?? [])).toEqual([0]);
  });

  it('merge_clusters on a named dataset merges in its selected copy, and says when nothing merged', async () => {
    useBrowserStore.setState({ selectedDatasets: new Set(['copy']) } as Partial<BrowserState>);
    const none = await executeBrowserAction({ type: 'merge_clusters', dataset_ids: ['ds1'] });
    expect(none).toMatch(/nothing merged/);
    useBrowserStore.getState().setClusterSelection('copy', [1, 2]);
    const message = await executeBrowserAction({ type: 'merge_clusters', dataset_ids: ['ds1'] });
    expect(message).toMatch(/Merged the selected clusters in 1 panel/);
    const st = useBrowserStore.getState();
    expect(new Set(Object.values(st.clusterAssignments.copy)).size).toBe(1);
    expect(st.clusterAssignments.ds1).toEqual({ r1: 0, r2: 1 });
  });

  it('clustering by saved footprints stores absolute regions and resets the old focus', async () => {
    useBrowserStore.setState({
      clusterFocus: { ds1: new Set([5]) },
      footprintGroups: [{
        id: 'g1', name: 'A', color: '#f00', enabled: true, sourceIndex: -1,
        referenceAbsStart: 1100, referenceAbsEnd: 1150, referenceChrom: '2R', sizeMin: 10, sizeMax: 60,
      }],
    } as unknown as Partial<BrowserState>);
    vi.stubGlobal('fetch', vi.fn(async () => okResponse({
      co_occupancy: { ds1: { per_group: [{ ids_with: ['r1'], ids_without: ['r2'] }] } },
    })));
    await executeBrowserAction({ type: 'cluster_by_saved_footprints', dataset_id: 'ds1' });
    const st = useBrowserStore.getState();
    expect(st.clusterPeakRegions.map(r => [r.start, r.end])).toEqual([[1100, 1150]]);
    expect(st.clusterFocus.ds1 ?? null).toBeNull();
  });

  it('clustering by saved footprints is dropped when the clustering changes meanwhile', async () => {
    useBrowserStore.setState({
      footprintGroups: [{
        id: 'g1', name: 'A', color: '#f00', enabled: true, sourceIndex: -1,
        referenceAbsStart: 1100, referenceAbsEnd: 1150, referenceChrom: '2R', sizeMin: 10, sizeMax: 60,
      }],
    } as unknown as Partial<BrowserState>);
    vi.stubGlobal('fetch', vi.fn(async () => {
      // Another clustering (e.g. a branch switch) lands while the analysis runs.
      useBrowserStore.getState().setClusterAssignments('ds1', { r1: 3, r2: 3 });
      return okResponse({ co_occupancy: { ds1: { per_group: [{ ids_with: ['r1'], ids_without: ['r2'] }] } } });
    }));
    const message = await executeBrowserAction({ type: 'cluster_by_saved_footprints' });
    expect(message).toMatch(/clustering changed/);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 3, r2: 3 });
  });

  it('clustering by saved footprints is dropped when the view moves meanwhile', async () => {
    useBrowserStore.setState({
      footprintGroups: [{
        id: 'g1', name: 'A', color: '#f00', enabled: true, sourceIndex: -1,
        referenceAbsStart: 1100, referenceAbsEnd: 1150, referenceChrom: '2R', sizeMin: 10, sizeMax: 60,
      }],
    } as unknown as Partial<BrowserState>);
    vi.stubGlobal('fetch', vi.fn(async () => {
      useBrowserStore.setState({ start: useBrowserStore.getState().start + 5000, end: useBrowserStore.getState().end + 5000 });
      return okResponse({ co_occupancy: { ds1: { per_group: [{ ids_with: ['r1'], ids_without: ['r2'] }] } } });
    }));
    const message = await executeBrowserAction({ type: 'cluster_by_saved_footprints' });
    expect(message).toMatch(/view moved/);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 0, r2: 1 });
  });
});

describe('round-5 action fixes', () => {
  beforeEach(() => {
    resetStore();
    useBrowserStore.setState({
      clusterAssignments: { ds1: { r1: 0, r2: 1, r3: 1 } },
      clusterOrder: { ds1: [0, 1] },
      clusterPeakRegions: [{ start: 1100, end: 1200 }],
    } as Partial<BrowserState>);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    registerScanRunner(null);
  });

  it('a dissolve response is dropped when the clustering changed while it ran', async () => {
    const newer = { r1: 5, r2: 5, r3: 6 };
    vi.stubGlobal('fetch', vi.fn(async () => {
      useBrowserStore.getState().setClusterAssignments('ds1', newer);
      return okResponse({ results: { ds1: { assignments: { r1: 1, r2: 1, r3: 1 } } } });
    }));
    const message = await executeBrowserAction({ type: 'dissolve_cluster', cluster_id: 0 });
    expect(message).toMatch(/changed while it ran/);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual(newer);
  });

  it('a merge response is dropped when another branch is shown meanwhile', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      useBrowserStore.setState({ activeClusterTreeNodeId: 'branch-b' } as Partial<BrowserState>);
      return okResponse({ results: { ds1: { assignments: { r1: 1, r2: 1, r3: 1 } } }, dissolved: [{ cluster: 0 }] });
    }));
    const message = await executeBrowserAction({ type: 'auto_cull_clusters' });
    expect(message).toMatch(/changed while it ran/);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 0, r2: 1, r3: 1 });
  });

  it('scan_peaks finishes only when the scan has', async () => {
    let scanned = false;
    registerScanRunner(async () => {
      await new Promise(resolve => setTimeout(resolve, 20));
      scanned = true;
    });
    await executeBrowserAction({ type: 'scan_peaks' });
    expect(scanned).toBe(true);
  });

  it('a failed motif query never reports the view\'s cached hits for another region', async () => {
    useBrowserStore.setState({
      orthogonalTracks: [{ index: 3, label: 'CTCF', category: 'motif' }],
      orthogonalTrackData: { 3: { intervals: [{ start: 1200, end: 1300, name: 'm' }] } },
    } as never);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('boom', { status: 500 })));
    await expect(executeBrowserAction({ type: 'query_motif_overlaps', chrom: '3', start: 1000, end: 2000 }))
      .rejects.toThrow(/Motif query failed/);
    // Inside the view, the cached intervals still answer.
    const message = await executeBrowserAction({ type: 'query_motif_overlaps', chrom: '2R', start: 1000, end: 2000 });
    expect(message).toMatch(/CTCF:m 2R:1200-1300/);
  });

  it('cluster_peaks scopes to displayed activeReadIds, records displayed_only_v1, enables dynamic clustering, and rejects unready/stale panels', async () => {
    const fetchMock = vi.fn(async (_url: unknown, init?: RequestInit) => {
      const reqBody = init?.body ? JSON.parse(String(init.body)) : {};
      if (reqBody.commit_staged_fits) return okResponse({ results: {}, committed: true });
      return okResponse({
        results: { ds1: { assignments: { r_shown_1: 0, r_shown_2: 1 }, cluster_counts: { 0: 1, 1: 1 } } },
        cluster_centroids: { 0: [1], 1: [0] },
        cluster_peak_widths: [1],
        staged_fit_id: 'staged-fit-1',
      });
    });
    vi.stubGlobal('fetch', fetchMock);
    useBrowserStore.setState({
      clusterPreparationCount: 0,
      activeReadIds: { ds1: ['r_shown_1', 'r_shown_2'] },
      readTrackStatus: {},
      peakRules: [{ id: 'acc', enabled: true }],
      peaksByRule: { acc: [{ start: 1200, end: 1300, index: 0, layer: 0 }] },
      selectedPeaks: new Set([0]),
    } as unknown as Partial<BrowserState>);

    // Without ready readTrackStatus at the current viewport, displayed-only mode refuses instead of sending stale IDs.
    const blocked = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(blocked).toMatch(/still loading/i);
    expect(fetchMock).not.toHaveBeenCalled();

    // Once readTrackStatus matches the current viewport, displayed-only clustering runs cleanly.
    useBrowserStore.setState({
      readTrackStatus: {
        ds1: { datasetId: 'ds1', chrom: '2R', start: 1000, end: 2000, loading: false, fetchFailed: false, warning: null, zoomedOut: false, stale: false, displayed: 2, working: 2, inScope: 2 },
      },
    } as unknown as Partial<BrowserState>);

    await executeBrowserAction({ type: 'cluster_selected_peaks' });

    const clusterCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/api/cluster_all'));
    expect(clusterCall).toBeTruthy();
    const [_url, init] = clusterCall as unknown as [string, RequestInit];
    const body = JSON.parse(String(init.body));
    expect(body.preparation_sample_count).toBeUndefined();
    expect(body.viewports[0].read_ids).toEqual(['r_shown_1', 'r_shown_2']);
    expect(useBrowserStore.getState().clusterPreparationSamples.ds1?.method).toBe('displayed_only_v1');
    expect(useBrowserStore.getState().clusterPreparationSamples.ds1?.fit_cohort_key).toBeTruthy();
    expect(useBrowserStore.getState().restoredClusterViewport).toEqual({ chrom: '2R', start: 1000, end: 2000 });
    expect(useBrowserStore.getState().dynamicClustering).toBe(true);
  });

  it('Round 15 regressions: seed change aborts displayed commit (H1/M3), active tree & saved restore drop stale prep (H4/M1/M2), and dynamic publish reports rejection (H2)', async () => {
    const { publishAcceptedDynamicAssignments } = await import('../api/clustering');

    // H1 + M3: Changing analysisSampleSeed while displayed-only clustering runs aborts and rejects commit.
    let capturedSignal: AbortSignal | undefined;
    let commitCalled = false;
    vi.stubGlobal('fetch', vi.fn(async (_url: unknown, init?: RequestInit) => {
      const reqBody = init?.body ? JSON.parse(String(init.body)) : {};
      if (reqBody.commit_staged_fits) {
        commitCalled = true;
        return okResponse({ results: {}, committed: true });
      }
      if (reqBody.rollback_staged_fits) {
        return okResponse({ results: {}, rolled_back: false, revoked: true, clean: true });
      }
      capturedSignal = init?.signal ?? undefined;
      useBrowserStore.setState({ analysisSampleSeed: 'changed-seed' } as Partial<BrowserState>);
      return okResponse({
        results: { ds1: { assignments: { r_shown_1: 0, r_shown_2: 1 }, cluster_counts: { 0: 1, 1: 1 } } },
        staged_fit_id: 'staged-seed-1',
      });
    }));
    useBrowserStore.setState({
      clusterPreparationCount: 0,
      analysisSampleSeed: 'initial-seed',
      activeReadIds: { ds1: ['r_shown_1', 'r_shown_2'] },
      readTrackStatus: {
        ds1: { datasetId: 'ds1', chrom: '2R', start: 1000, end: 2000, loading: false, fetchFailed: false, warning: null, zoomedOut: false, stale: false, displayed: 2, working: 2, inScope: 2 },
      },
      peakRules: [{ id: 'acc', enabled: true }],
      peaksByRule: { acc: [{ start: 1200, end: 1300, index: 0, layer: 0 }] },
      selectedPeaks: new Set([0]),
      clusterAssignments: {},
      clusterPreparationSamples: {},
    } as unknown as Partial<BrowserState>);
    const seedMsg = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(seedMsg).toMatch(/cohort settings changed|cancelled/i);
    expect(capturedSignal?.aborted).toBe(true);
    expect(commitCalled).toBe(false);
    expect(useBrowserStore.getState().clusterAssignments).toEqual({});

    // H4 + M1 + M2: mirrored replacement drops active node prep; refill off preserves prep;
    // restoring a saved full clustering clears stale displayed_only_v1 prep.
    const dispPrep = {
      dataset_id: 'ds1', result_key: 'ds1', chrom: '2R', start: 1000, end: 2000,
      method: 'displayed_only_v1', sample_seed: 's', target_names: 2, selected_names: 2,
      total_alignments: 2, prepared_reads: 2, used: 2, fingerprint: 'fp',
      fitted_read_ids: ['r1', 'r2'],
    };
    const baseAssign = { r1: 0, r2: 1 };
    const refilledAssign = { r1: 0, r2: 1, r3: 0 };
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterAssignments: { ds1: refilledAssign },
      clusterPreparationSamples: { ds1: dispPrep },
      clusterRefill: true,
      clusterRefillInfo: { ds1: { key: 'k', base: baseAssign, written: refilledAssign, scanned: 3, total: 3 } },
      activeClusterTreeNodeId: 'root1',
      clusterTreeNodes: {
        root1: {
          id: 'root1', parentId: null, name: 'Root', createdAt: 1,
          chrom: '2R', start: 1000, end: 2000,
          assignments: { ds1: baseAssign }, order: {}, labelSpaces: {},
          patterns: {}, centroids: {}, peakWidths: [], peakRegions: [],
          preparationSamples: { ds1: dispPrep },
          focus: {}, filter: {}, sortOrder: {},
        },
      } as any,
    } as unknown as Partial<BrowserState>);

    // M2: Turning refill off restores base assignments while keeping displayed_only_v1 provenance.
    useBrowserStore.getState().setClusterRefill(false);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual(baseAssign);
    expect(useBrowserStore.getState().clusterPreparationSamples.ds1?.method).toBe('displayed_only_v1');

    // H4: Mirrored full replacement drops displayed_only_v1 from BOTH live store and active tree node.
    useBrowserStore.getState().setClusterAssignments('ds1', { r1: 0, r2: 1, r3: 1 });
    expect(useBrowserStore.getState().clusterPreparationSamples.ds1).toBeUndefined();
    expect(useBrowserStore.getState().clusterTreeNodes.root1?.preparationSamples?.ds1).toBeUndefined();

    // M1: Save full clustering A, overwrite with displayed-only fit B, restore A -> B's prep is cleared.
    useBrowserStore.getState().saveCurrentClustering('Full Fit A');
    const savedId = useBrowserStore.getState().savedClusters[useBrowserStore.getState().savedClusters.length - 1].id;
    useBrowserStore.setState({
      clusterAssignments: { ds1: { r1: 1 } },
      clusterPreparationSamples: { ds1: dispPrep },
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().restoreSavedCluster(savedId);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ r1: 0, r2: 1, r3: 1 });
    expect(useBrowserStore.getState().clusterPreparationSamples.ds1).toBeUndefined();

    // H2: publishAcceptedDynamicAssignments retries once on transport error and reports server rejection.
    let attempts = 0;
    vi.stubGlobal('fetch', vi.fn(async () => {
      attempts += 1;
      if (attempts === 1) throw new TypeError('network blip');
      return okResponse({ published: true, published_datasets: ['ds1'] });
    }));
    const retryOk = await publishAcceptedDynamicAssignments('2R', 1000, 2000, { ds1: { r1: 0 } }, 'fit-1', { ds1: 'tok-1' });
    expect(attempts).toBe(2);
    expect(retryOk).toEqual({ ok: true, publishedDatasets: ['ds1'], localOnlyDatasets: [], rejectedDatasets: [] });

    vi.stubGlobal('fetch', vi.fn(async () => okResponse({ published: false, published_datasets: [] })));
    const rejected = await publishAcceptedDynamicAssignments('2R', 1000, 2000, { ds1: { r1: 0 } }, 'fit-1', { ds1: 'tok-stale' });
    expect(rejected).toEqual({ ok: false, publishedDatasets: [], localOnlyDatasets: [], rejectedDatasets: ['ds1'] });

    // Round 16 H3: commitStagedClusterFits retries once on ambiguous transport error so lost acknowledgements reconcile.
    const { commitStagedClusterFits } = await import('../api/clustering');
    let commitAttempts = 0;
    vi.stubGlobal('fetch', vi.fn(async () => {
      commitAttempts += 1;
      if (commitAttempts === 1) throw new TypeError('connection reset after commit');
      return okResponse({ results: {}, committed: true });
    }));
    expect(await commitStagedClusterFits('2R', 1000, 2000, ['sid-1'])).toBe(true);
    expect(commitAttempts).toBe(2);

    // Round 16 M3 + Round 37 H9: panelDisplayScope preserves conjunctive filter_groups + alias_keys
    // for mixed qualified + notebook QNAME filters without emitting a provisional read_ids list.
    const { panelDisplayScope, assignmentsInScope: assignmentsInScopeM3 } = await import('../utils/panelDisplayScope');
    const qScope = panelDisplayScope({
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, subTracks: [] } as any],
      chrom: '2R', start: 1000, end: 2000,
      filteredReadIds: { ds1: new Set(['alignment-record:v1:libA:shared']) },
      jupyterReadFilter: { ds1: ['shared'] },
      activeReadKeys: { ds1: { 'alignment-record:v1:libA:shared': ['shared', 'alignment-record:v1:libA:shared'] } },
    }, {}, 'ds1');
    expect(qScope.read_ids).toBeUndefined();
    expect(qScope.filter_groups).toEqual([['alignment-record:v1:libA:shared'], ['shared']]);
    expect(assignmentsInScopeM3({ 'alignment-record:v1:libA:shared': 0, other: 1 }, qScope)).toEqual({ 'alignment-record:v1:libA:shared': 0 });

    // Round 16 M6: remapDatasetIds remaps clusterPreparationSamples, tree node preparationSamples, and savedClusters.
    const { remapDatasetIds } = await import('../stores/historySlice');
    const remapped = remapDatasetIds({
      clusterAssignments: { ds1: { r1: 0 } },
      clusterPreparationSamples: { ds1: { dataset_id: 'ds1', result_key: 'ds1', fitted_read_ids: ['ds1'] } },
      clusterTreeNodes: { n1: { id: 'n1', assignments: { ds1: { r1: 0 } }, preparationSamples: { ds1: { dataset_id: 'ds1', result_key: 'ds1', fitted_read_ids: ['r1'] } } } },
    }, { ds1: 'ds2' });
    expect((remapped.clusterPreparationSamples as any).ds2).toEqual({ dataset_id: 'ds2', result_key: 'ds2', fitted_read_ids: ['ds1'] });
    expect((remapped.clusterTreeNodes as any).n1.preparationSamples.ds2).toEqual({ dataset_id: 'ds2', result_key: 'ds2', fitted_read_ids: ['r1'] });

    // Round 16 M9 & Round 17 M8: comma-containing QNAMEs are treated as lossy, excluded from CSV filter_ids,
    // and preserved intact by keepPinnedReads.
    const { hasLossyNormalizedIds, requestFilterParamFromSets, keepPinnedReads } = await import('../components/tracks/read-track/useReadTrackData');
    expect(hasLossyNormalizedIds(new Set(['movie,pass1']))).toBe(true);
    expect(requestFilterParamFromSets(new Set(['movie,pass1']))).toBe('');
    const poolRows = [{ id: 'a' }, { id: 'movie,pass1' }] as any[];
    expect(keepPinnedReads([poolRows[0]], poolRows, ['movie,pass1']).map(r => r.id)).toEqual(['a', 'movie,pass1']);

    // Round 17 M4: simultaneous dataset swap {a:'b', b:'c'} remaps preparationSamples exactly once everywhere.
    const swapped = remapDatasetIds({
      clusterPreparationSamples: { a: { dataset_id: 'a', result_key: 'a', fitted_read_ids: ['a'] } },
      clusterTreeNodes: { n1: { id: 'n1', preparationSamples: { a: { dataset_id: 'a', result_key: 'a', fitted_read_ids: ['a'] } } } },
      savedClusters: [{
        id: 'sc1',
        assignments: { a: { r1: 0 } },
        order: {},
        preparationSamples: { a: { dataset_id: 'a', result_key: 'a' } },
        panelResults: [{ stateKey: 'a', datasetId: 'a', assignments: { r1: 0 }, preparationSample: { dataset_id: 'a', result_key: 'a' } }],
      }],
    }, { a: 'b', b: 'c' });
    expect((swapped.clusterPreparationSamples as any).b).toEqual({ dataset_id: 'b', result_key: 'b', fitted_read_ids: ['a'] });
    expect((swapped.clusterTreeNodes as any).n1.preparationSamples.b).toEqual({ dataset_id: 'b', result_key: 'b', fitted_read_ids: ['a'] });
    expect((swapped.savedClusters as any)[0].preparationSamples.b).toEqual({ dataset_id: 'b', result_key: 'b' });
    expect((swapped.savedClusters as any)[0].panelResults[0].preparationSample).toEqual({ dataset_id: 'b', result_key: 'b' });

    // Round 17 M3: history serialize/deserialize preserves explicit loadAllReads and unlimited backgroundReadCap=null.
    const { serializeState, deserializeSavedState } = await import('../stores/historySlice');
    useBrowserStore.setState({ loadAllReads: { ds1: true }, backgroundReadCap: null } as unknown as Partial<BrowserState>);
    const snap = serializeState(useBrowserStore.getState());
    expect(snap.loadAllReads).toEqual({ ds1: true });
    expect(snap.backgroundReadCap).toBeNull();
    const restored = deserializeSavedState(snap);
    expect(restored.loadAllReads).toEqual({ ds1: true });
    expect(restored.backgroundReadCap).toBeNull();

    // Round 18 H1 + H4 + M5: dynamic merge preserves immutable fitted labels, tracks dynamic additions
    // separately so strict refill reclassifies them, and mergeRefill preserves "__proto__" read IDs.
    const { mergeRefill, fittedOnlyAssignments } = await import('../features/clusterRefill/clusterRefill');
    useBrowserStore.setState({
      clusterAssignments: { ds1: { fitted_r: 0 } },
      clusterDynamicAdded: {},
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().setClusterAssignments('ds1', { fitted_r: 3, pan_r: 0 }, { mirror: false, merge: true });
    expect(useBrowserStore.getState().clusterAssignments.ds1.fitted_r).toBe(0); // immutable!
    expect(useBrowserStore.getState().clusterAssignments.ds1.pan_r).toBe(0);
    expect(useBrowserStore.getState().clusterDynamicAdded.ds1.pan_r).toBe(0);
    const cleanBase = fittedOnlyAssignments(
      useBrowserStore.getState().clusterAssignments.ds1,
      useBrowserStore.getState().clusterDynamicAdded.ds1,
    );
    expect(cleanBase).toEqual({ fitted_r: 0 });
    const refilled = mergeRefill(cleanBase, { fitted_r: -1, pan_r: -1, ['__proto__']: 2 } as Record<string, number>);
    expect(refilled.final.fitted_r).toBe(0);
    expect(refilled.final.pan_r).toBe(-1);
    expect(Object.prototype.hasOwnProperty.call(refilled.final, '__proto__')).toBe(true);
    expect(refilled.final['__proto__']).toBe(2);
    expect(refilled.total).toBe(3);

    // Round 18 M4: refillRequestKey includes pinnedReadIds so pinning a read triggers a fresh refill.
    const { refillRequestKey } = await import('../features/clusterRefill/useClusterRefill');
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterRefill: true,
      clusterAssignments: { ds1: { r1: 0, r2: 1 } },
      clusterFocus: { ds1: new Set([1]) },
      clusterModelSignature: 'sig-1',
      clusterPatterns: { 0: [1], 1: [0] },
      clusterPeakRegions: [{ start: 1100, end: 1200, mode: 'nuc' }],
      clusterLabelSpace: { ds1: 'fit-1' },
      clusterModelLabelSpace: 'fit-1',
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, subTracks: [] } as any],
    } as unknown as Partial<BrowserState>);
    const kNoPin = refillRequestKey(useBrowserStore.getState(), 'ds1', {}, { revision: 0, ready: true }, []);
    const kWithPin = refillRequestKey(useBrowserStore.getState(), 'ds1', {}, { revision: 0, ready: true }, ['r2']);
    expect(kNoPin).toBeTruthy();
    expect(kWithPin).not.toBe(kNoPin);

    // Round 19 H1: stale clusterDynamicAdded never strips newly imported, subclustered, or cleared assignments,
    // and liveOnlyFigureFields omits orphaned dynamic additions.
    const { serializeState: serializeStateR19 } = await import('../stores/historySlice');
    const { liveOnlyFigureFields } = await import('../hooks/useLiveFigureState');
    const { formatClusterAssignmentsForState } = await import('../utils/dataExportActions');
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterAssignments: { ds1: {} },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().setClusterAssignments('ds1', { r: 0 }, { mirror: false, merge: true });
    expect(useBrowserStore.getState().clusterDynamicAdded.ds1).toEqual({ r: 0 });
    // Authoritative replacement (e.g. direct setState during import) with stale clusterDynamicAdded left behind:
    // owner binding guarantees serializeState keeps { r: 0, q: 1 } intact!
    useBrowserStore.setState({ clusterAssignments: { ds1: { r: 0, q: 1 } } } as unknown as Partial<BrowserState>);
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.ds1).toEqual({ r: 0, q: 1 });
    expect(liveOnlyFigureFields(useBrowserStore.getState() as unknown as Record<string, unknown>).clusterDynamicAdded).toEqual({});
    // resetClusterState and commitSubcluster explicitly clear clusterDynamicAdded.
    useBrowserStore.getState().setClusterAssignments('ds1', { pan_x: 0 }, { mirror: false, merge: true });
    expect(useBrowserStore.getState().clusterDynamicAdded.ds1).toEqual({ pan_x: 0 });
    // Round 19 M6: TSV export matches session membership (excludes transient pan_x projection).
    const tsv = formatClusterAssignmentsForState(useBrowserStore.getState());
    expect(tsv).toContain('r\t');
    expect(tsv).toContain('q\t');
    expect(tsv).not.toContain('pan_x');
    const rootNodeId = useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'Root' });
    expect(rootNodeId).toBeTruthy();
    expect(useBrowserStore.getState().clusterTreeNodes[rootNodeId!].assignments.ds1).toEqual({ r: 0, q: 1 });
    const subId = useBrowserStore.getState().commitSubcluster({ ds1: { r: 0 } }, { sourceClusterIds: [0] });
    expect(subId).toBeTruthy();
    expect(useBrowserStore.getState().clusterDynamicAdded).toEqual({});
    useBrowserStore.getState().resetClusterState();
    expect(useBrowserStore.getState().clusterDynamicAdded).toEqual({});

    // Round 19 M3: focused refill on a dynamically populated panel (empty immutable fitted base) stays eligible after applyRefillResult.
    const { applyRefillResult, staleRefills } = await import('../features/clusterRefill/useClusterRefill');
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterRefill: true,
      clusterRefillInfo: {},
      clusterAssignments: { dsB: {} },
      clusterDynamicAdded: {},
      clusterFocus: { dsB: new Set([0]) },
      clusterModelSignature: 'sig-m3',
      clusterPatterns: { 0: [1] },
      clusterPeakRegions: [{ start: 1100, end: 1200, mode: 'nuc' }],
      clusterLabelSpace: { dsB: 'fit-m3' },
      clusterModelLabelSpace: 'fit-m3',
      activeClusterTreeNodeId: null,
      panels: [{ id: 'pB', contentType: 'dataset', datasetId: 'dsB', stateKey: 'dsB', collapsed: false, subTracks: [] } as any],
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().setClusterAssignments('dsB', { r: 0 }, { mirror: false, merge: true, labelSpace: 'fit-m3' });
    const reqKeyB = refillRequestKey(useBrowserStore.getState(), 'dsB', {}, { revision: 0, ready: true }, []);
    expect(reqKeyB).toBeTruthy();
    applyRefillResult(
      { datasetId: 'dsB', keys: ['dsB'], requestKey: reqKeyB!, modelSpace: 'fit-m3', scope: {} },
      { results: { dsB: { assignments: { r: -1, z: 0 }, working_count: 2 } } },
    );
    expect(useBrowserStore.getState().clusterAssignments.dsB).toEqual({ r: -1, z: 0 });
    expect(staleRefills(useBrowserStore.getState(), {}, { revision: 0, ready: true }, [])).toEqual([]);

    // Round 19 M1: syncActiveClusterTreeNode / captureActiveClusterTreeNode preserve original fit viewport when passed.
    useBrowserStore.setState({
      chrom: '2R', start: 1050, end: 2050,
      clusterAssignments: { ds1: { r1: 0 } },
      clusterDynamicAdded: {},
      clusterTreeNodes: {},
      clusterTreeRootIds: [],
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    const fitNodeId = useBrowserStore.getState().captureActiveClusterTreeNode({
      name: 'All reads',
      viewport: { chrom: '2R', start: 1000, end: 2000 },
    });
    expect(useBrowserStore.getState().clusterTreeNodes[fitNodeId!].start).toBe(1000);
    expect(useBrowserStore.getState().clusterTreeNodes[fitNodeId!].end).toBe(2000);
    useBrowserStore.getState().syncActiveClusterTreeNode({ viewport: { chrom: '2R', start: 1000, end: 2000 } });
    expect(useBrowserStore.getState().clusterTreeNodes[fitNodeId!].start).toBe(1000);
    expect(useBrowserStore.getState().clusterTreeNodes[fitNodeId!].end).toBe(2000);

    // Round 19 H2: runViewsStillCurrent(..., 'panOrZoom') rejects an unrelated panel locus even when main viewport stayed put.
    const { captureRunViews, runViewsStillCurrent } = await import('../utils/panelRunScope');
    const stStartH2 = {
      chrom: '2R', start: 1000, end: 2000,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', viewportOverride: { chrom: '2R', start: 1000, end: 2000 } } as any],
    };
    const viewsH2 = captureRunViews(stStartH2, ['ds1']);
    const stUnrelatedPanel = {
      chrom: '2R', start: 1000, end: 2000,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', viewportOverride: { chrom: '3L', start: 7000, end: 8000 } } as any],
    };
    expect(runViewsStillCurrent(viewsH2, stUnrelatedPanel, 'panOrZoom')).toBe(false);
    const stPannedPanel = {
      chrom: '2R', start: 1000, end: 2000,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', viewportOverride: { chrom: '2R', start: 1050, end: 2050 } } as any],
    };
    expect(runViewsStillCurrent(viewsH2, stPannedPanel, 'panOrZoom')).toBe(true);

    // Round 20 H2: durable graph merges (transientDynamic: false / mirror: true) are NOT placed in clusterDynamicAdded
    // and survive session serialization + TSV export intact.
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterAssignments: { ds1: { x: 0, y: -2 } },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'Graph root' });
    useBrowserStore.getState().setClusterAssignments('ds1', { x: 1, y: 1, z: 2 }, { mirror: true, merge: true, transientDynamic: false });
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ x: 0, y: 1, z: 2 });
    expect(useBrowserStore.getState().clusterDynamicAdded.ds1).toBeUndefined();
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.ds1).toEqual({ x: 0, y: 1, z: 2 });
    expect(formatClusterAssignmentsForState(useBrowserStore.getState())).toContain('z\t');

    // Round 20 M1: partial restore & merge on A preserve B's transient dynamic metadata and never promote B's pan read into tree/export.
    const { restoredClusteringState } = await import('../stores/clusterSlice');
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterAssignments: { dsA: { a1: 0, a2: 1 }, dsB: { q: 1, u: 0 } },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
      clusterOrder: { dsA: [0, 1], dsB: [0, 1] },
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    const rootM1 = useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'Root M1' })!;
    useBrowserStore.getState().setClusterAssignments('dsB', { z: 0 }, { mirror: false, merge: true, transientDynamic: true });
    expect(useBrowserStore.getState().clusterDynamicAdded.dsB).toEqual({ z: 0 });
    // Partial restore replacing only dsA keeps dsB's clusterDynamicAdded intact!
    const partialRestored = restoredClusteringState(
      { chrom: '2R', start: 1000, end: 2000, mergeLog: null, metricCohort: {} },
      useBrowserStore.getState(),
      { dsA: { a1: 2 }, dsB: useBrowserStore.getState().clusterAssignments.dsB },
    );
    expect(partialRestored.clusterDynamicAdded.dsB).toEqual({ z: 0 });
    // Merging dsA keeps dsB's temporary z out of the tree node snapshot!
    useBrowserStore.setState({ selectedClusters: { dsA: new Set([0, 1]) } } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().mergeSelectedClusters(['dsA']);
    expect(useBrowserStore.getState().clusterTreeNodes[rootM1].assignments.dsB).toEqual({ q: 1, u: 0 });
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.dsB).toEqual({ q: 1, u: 0 });

    // Round 20 M4: liveOnlyFigureFields includes clusterRefillInfo ownership for dynamically populated refilled panels.
    const liveRefillMap = { r: -1, z: 0 };
    useBrowserStore.setState({
      clusterAssignments: { dsB: liveRefillMap },
      clusterRefillInfo: { dsB: { requestKey: 'rk', total: 2, counts: { '0': 1 }, added: 2, base: {}, written: liveRefillMap } },
    } as unknown as Partial<BrowserState>);
    expect(liveOnlyFigureFields(useBrowserStore.getState() as unknown as Record<string, unknown>).clusterRefillInfo).toEqual({ dsB: true });

    // Round 21 M1: Unmerge and Split back validate and replay against fitAssignments(), never promoting temporary pan projections.
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      clusterAssignments: { ds1: { a: 0, b: 1 } },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
      clusterOrder: { ds1: [0, 1] },
      clusterMergeLog: null,
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().captureActiveClusterTreeNode({ name: 'Merge root' });
    useBrowserStore.getState().setClusterAssignments('ds1', { z: 1 }, { mirror: false, merge: true, transientDynamic: true });
    useBrowserStore.setState({ selectedClusters: { ds1: new Set([0, 1]) } } as unknown as Partial<BrowserState>);
    expect(useBrowserStore.getState().mergeSelectedClusters(['ds1'])).toBe(1);
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.ds1).toEqual({ a: 0, b: 0 });
    expect(useBrowserStore.getState().toggleClusterMerge()).toBe(true);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ a: 0, b: 1 });
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.ds1).toEqual({ a: 0, b: 1 });
    expect(useBrowserStore.getState().toggleClusterMerge()).toBe(true);
    const stepId = useBrowserStore.getState().clusterMergeLog!.steps[0].id;
    expect(useBrowserStore.getState().splitBackMergedCluster(stepId, 1)).toBe(true);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ a: 0, b: 1 });
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.ds1).toEqual({ a: 0, b: 1 });

    // Round 21 H2: delayed displayed-only commit drops fit if displayed membership changed at the same viewport (e.g. panel resize).
    let releaseCommit!: () => void;
    const commitGate = new Promise<void>(resolve => { releaseCommit = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        if (body.commit_staged_fits) {
          await commitGate;
          throw new DOMException('aborted', 'AbortError');
        }
        if (body.check_staged_commit_receipts) {
          return new Response(JSON.stringify({ committed: true, still_current: true, superseded: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r21-h2',
          results: { ds1: { assignments: { x: 0, y: 1 } } },
          cluster_centroids: { 0: [1], 1: [0] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      datasets: [{ id: 'ds1', label: 'Dataset 1' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, subTracks: [] } as any],
      selectedDatasets: new Set<string>(),
      clusterPreparationCount: 0,
      clusterAssignments: {},
      clusterDynamicAdded: {},
      clusterPreparationSamples: {},
      activeClusterTreeNodeId: null,
      activeReadIds: { ds1: ['x', 'y'] },
      readTrackStatus: { ds1: { datasetId: 'ds1', chrom: '2R', start: 1000, end: 2000, loading: false, fetchFailed: false, warning: null, zoomedOut: false, stale: false, displayed: 2, working: 2, inScope: 2 } },
      peakRules: [{ id: 'acc', enabled: true }],
      peaksByRule: { acc: [{ start: 1200, end: 1300, index: 0, layer: 0 }] },
      selectedPeaks: new Set([0]),
    } as unknown as Partial<BrowserState>);
    const pendingH2 = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    // Resize shrinks displayed membership to ['x'] at the exact same viewport before commit ack returns.
    useBrowserStore.setState({ activeReadIds: { ds1: ['x'] } } as unknown as Partial<BrowserState>);
    releaseCommit();
    const msgH2 = await pendingH2;
    expect(msgH2).toMatch(/dropped|cancelled/i);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toBeUndefined();

    // Round 22 H2: analysisInputsStillCurrent catches analysisSampleCount and selectedPeaks changes during commit ack.
    const { analysisInputsStillCurrent } = await import('../utils/progressiveAnalysis');
    const stBase22 = useBrowserStore.getState();
    expect(analysisInputsStillCurrent(stBase22, stBase22)).toBe(true);
    expect(analysisInputsStillCurrent(stBase22, { ...stBase22, analysisSampleCount: 5000 })).toBe(false);
    expect(analysisInputsStillCurrent(stBase22, { ...stBase22, selectedPeaks: new Set([1]) })).toBe(false);

    // Round 22 M1 + M2: mergeLogStatus validates against fitAssignments() and clusterMergeInputs builds fitted payloads while preserving live sources.
    const { mergeLogStatus } = await import('../stores/clusterMergeLog');
    const { clusterMergeInputs } = await import('../components/controls/cluster-detail/clusterChartScope');
    const { fitAssignments } = await import('../features/clusterRefill/clusterRefill');
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      datasets: [{ id: 'ds1', label: 'Dataset 1' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'copy', collapsed: false, subTracks: [] } as any],
      clusterAssignments: { copy: { a: 0, b: 1 } },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
      clusterOrder: { copy: [0, 1] },
      clusterMergeLog: null,
      clusterPeakRegions: [{ start: 1200, end: 1300, mode: 'accessibility' }],
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().setClusterAssignments('copy', { z: 1 }, { mirror: false, merge: true, transientDynamic: true });
    // M2: clusterMergeInputs sends ONLY fitted { a: 0, b: 1 } while keeping live map as sources.
    const mergeIn = clusterMergeInputs(useBrowserStore.getState(), ['copy'], { copy: 'ds1' });
    expect(mergeIn.rounds[0].assignments.ds1).toEqual({ a: 0, b: 1 });
    expect(mergeIn.rounds[0].sources?.ds1).toBe(useBrowserStore.getState().clusterAssignments.copy);
    // M1: after manual merge with dynamic z, mergeLogStatus validates against fitAssignments().
    useBrowserStore.setState({ selectedClusters: { copy: new Set([0, 1]) } } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().mergeSelectedClusters(['copy']);
    const stMerged22 = useBrowserStore.getState();
    expect(mergeLogStatus(stMerged22.clusterMergeLog, fitAssignments(stMerged22.clusterAssignments, stMerged22.clusterRefillInfo, stMerged22.clusterDynamicAdded))).toBe('merged');

    // Round 22 M3: duplicating a panel migrates clusterDynamicAdded alongside clusterAssignments so pan projections never become permanent.
    useBrowserStore.setState({
      panels: [{ id: 'p_orig', contentType: 'dataset', datasetId: 'ds1', collapsed: false, subTracks: [] } as any],
      clusterAssignments: { ds1: { a: 0 } },
      clusterDynamicAdded: {},
      clusterRefillInfo: {},
    } as unknown as Partial<BrowserState>);
    useBrowserStore.getState().setClusterAssignments('ds1', { z: 1 }, { mirror: false, merge: true, transientDynamic: true });
    useBrowserStore.getState().duplicatePanel('p_orig');
    expect(useBrowserStore.getState().clusterDynamicAdded.p_orig).toEqual({ z: 1 });
    expect(serializeStateR19(useBrowserStore.getState()).clusterAssignments.p_orig).toEqual({ a: 0 });

    // Round 22 M6: hasLossyNormalizedIds allows native alignment-record:... IDs to travel through filter_set.
    const { hasLossyNormalizedIds: hasLossy22 } = await import('../components/tracks/read-track/useReadTrackData');
    expect(hasLossy22(new Set(['alignment-record:v1:deadbeef']))).toBe(false);
    expect(hasLossy22(new Set(['r_99']))).toBe(true);

    // Round 23 H2 (pre-commit): changing analysisSampleCount or selectedPeaks while staging is pending
    // must abort BEFORE sending commit_staged_fits so the server fit is never overwritten.
    let releaseStageR23!: () => void;
    const stageGateR23 = new Promise<void>(resolve => { releaseStageR23 = resolve; });
    const sentBodiesR23Pre: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR23Pre.push(body);
        if (!body.commit_staged_fits && !body.rollback_staged_fits && !body.check_staged_commit_receipts) {
          await stageGateR23;
          return new Response(JSON.stringify({
            staged_fit_id: 'sf-r23-pre',
            results: { ds1: { assignments: { x: 0, y: 1 } } },
            cluster_centroids: { 0: [1], 1: [0] },
            cluster_peak_widths: [100],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({ committed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      datasets: [{ id: 'ds1', label: 'Dataset 1' } as any],
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, subTracks: [] } as any],
      selectedDatasets: new Set<string>(),
      clusterPreparationCount: 0,
      analysisSampleCount: 5001,
      clusterAssignments: { ds1: { old: 0 } },
      clusterDynamicAdded: {},
      clusterPreparationSamples: {},
      activeClusterTreeNodeId: null,
      activeReadIds: { ds1: ['x', 'y'] },
      readTrackStatus: { ds1: { datasetId: 'ds1', chrom: '2R', start: 1000, end: 2000, loading: false, fetchFailed: false, warning: null, zoomedOut: false, stale: false, displayed: 2, working: 2, inScope: 2 } },
      peakRules: [{ id: 'acc', enabled: true }],
      peaksByRule: { acc: [{ start: 1200, end: 1300, index: 0, layer: 0 }, { start: 1500, end: 1600, index: 1, layer: 0 }] },
      selectedPeaks: new Set([0]),
    } as unknown as Partial<BrowserState>);
    const pendingR23Pre = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    useBrowserStore.setState({ analysisSampleCount: 5000 } as unknown as Partial<BrowserState>);
    releaseStageR23();
    const msgR23Pre = await pendingR23Pre;
    expect(msgR23Pre).toMatch(/dropped|cancelled/i);
    expect(sentBodiesR23Pre.some(b => Boolean(b.commit_staged_fits))).toBe(false);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ old: 0 });

    // Round 23 H2 (post-commit rollback): invalidation during commit acknowledgement triggers rollback_staged_fits.
    let releaseCommitR23!: () => void;
    const commitGateR23 = new Promise<void>(resolve => { releaseCommitR23 = resolve; });
    const sentBodiesR23Post: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR23Post.push(body);
        if (body.commit_staged_fits) {
          await commitGateR23;
          return new Response(JSON.stringify({ committed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({ rolled_back: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r23-post',
          results: { ds1: { assignments: { x: 0, y: 1 } } },
          cluster_centroids: { 0: [1], 1: [0] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const pendingR23Post = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    useBrowserStore.setState({ selectedPeaks: new Set([1]) } as unknown as Partial<BrowserState>);
    releaseCommitR23();
    const msgR23Post = await pendingR23Post;
    expect(msgR23Post).toMatch(/dropped|cancelled/i);
    expect(sentBodiesR23Post.some(b => Array.isArray(b.rollback_staged_fits) && b.rollback_staged_fits[0] === 'sf-r23-post')).toBe(true);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ old: 0 });

    // Round 23 M1: compatible overlapping pan via setViewport() during commit acknowledgement must KEEP
    // the committed fit (fresh empty selectedGenes/clusterTreeNodes/clusterGroupLabels references do not discard it).
    let releasePanM1!: () => void;
    const panGateM1 = new Promise<void>(resolve => { releasePanM1 = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        if (body.commit_staged_fits) {
          await panGateM1;
          return new Response(JSON.stringify({ committed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r23-m1-pan',
          results: { ds1: { assignments: { x: 0, y: 1 } } },
          cluster_centroids: { 0: [1], 1: [0] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      selectedPeaks: new Set([0]),
      selectedGenes: [],
      clusterTreeNodes: {},
      clusterGroupLabels: {},
      clusterAssignments: {},
      clusterDynamicAdded: {},
      clusterPreparationSamples: {},
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    const pendingM1Pan = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    // Compatible pan retaining peak 0 (1200-1300) replaces empty collections via setViewport().
    useBrowserStore.getState().setViewport('2R', 1050, 2050);
    releasePanM1();
    const msgM1Pan = await pendingM1Pan;
    expect(msgM1Pan).not.toMatch(/dropped|cancelled/i);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ x: 0, y: 1 });

    // Round 24 H2: partially superseded commit receipt triggers rollback_staged_fits to clean up unaffected datasets.
    const sentBodiesR24H2: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR24H2.push(body);
        if (body.commit_staged_fits) throw new DOMException('aborted', 'AbortError');
        if (body.check_staged_commit_receipts) {
          return new Response(JSON.stringify({
            committed: false, still_current: false, superseded: true,
            partially_current: true, still_current_datasets: ['ds1'], superseded_datasets: ['ds2'],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({
            rolled_back: true, clean: true, rolled_back_datasets: ['ds1'], skipped_datasets: ['ds2'],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r24-h2-partial',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    useBrowserStore.setState({
      chrom: '2R', start: 1000, end: 2000,
      selectedPeaks: new Set([0]),
      clusterAssignments: { ds1: { orig: 0 } },
      clusterDynamicAdded: {},
      clusterPreparationSamples: {},
      activeClusterTreeNodeId: null,
    } as unknown as Partial<BrowserState>);
    const msgR24H2 = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(sentBodiesR24H2.some(b => Array.isArray(b.rollback_staged_fits) && b.rollback_staged_fits[0] === 'sf-r24-h2-partial')).toBe(true);
    expect(msgR24H2).toMatch(/rolled back/i);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ orig: 0 });

    // Round 24 M4: interrupted rollback retries 3 times, reconciles receipt, and explicitly reports
    // unresolved server state when neither rollback nor receipt reconciliation succeeds.
    let releaseCommitR24M4!: () => void;
    const commitGateR24M4 = new Promise<void>(resolve => { releaseCommitR24M4 = resolve; });
    let rollbackAttemptsM4 = 0;
    let receiptChecksM4 = 0;
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        if (body.commit_staged_fits) {
          await commitGateR24M4;
          return new Response(JSON.stringify({ committed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          rollbackAttemptsM4 += 1;
          throw new TypeError('network down');
        }
        if (body.check_staged_commit_receipts) {
          receiptChecksM4 += 1;
          throw new TypeError('network still down');
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r24-m4-fail',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const pendingR24M4 = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    useBrowserStore.setState({ analysisSampleCount: 4999 } as unknown as Partial<BrowserState>);
    releaseCommitR24M4();
    const msgR24M4 = await pendingR24M4;
    expect(rollbackAttemptsM4).toBe(3);
    expect(receiptChecksM4).toBe(2);
    expect(msgR24M4).toMatch(/rollback could not be confirmed|resync/i);
    expect(useBrowserStore.getState().clusterAssignments.ds1).toEqual({ orig: 0 });

    // Round 25 H1: lost commit ack (TypeError) followed by negative retry response (committed:false, superseded:true)
    // still reconciles receipt and triggers rollback_staged_fits when partially_current is true.
    let commitCallR25H1 = 0;
    const sentBodiesR25H1: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR25H1.push(body);
        if (body.commit_staged_fits) {
          commitCallR25H1 += 1;
          if (commitCallR25H1 === 1) throw new TypeError('lost ack');
          return new Response(JSON.stringify({ committed: false, still_current: false, superseded: true }), {
            status: 200, headers: { 'Content-Type': 'application/json' },
          });
        }
        if (body.check_staged_commit_receipts) {
          return new Response(JSON.stringify({
            committed: false, still_current: false, superseded: true,
            partially_current: true, found: true, unknown: false,
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({
            rolled_back: true, clean: true, unknown: false, rolled_back_datasets: ['ds1'], skipped_datasets: ['ds2'],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r25-h1-retry',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const msgR25H1 = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(commitCallR25H1).toBe(2);
    expect(sentBodiesR25H1.some(b => Array.isArray(b.rollback_staged_fits) && b.rollback_staged_fits[0] === 'sf-r25-h1-retry')).toBe(true);
    expect(msgR25H1).toMatch(/rolled back/i);

    // Round 25 M4: evicted/unknown receipt during rollback explicitly reports unresolved server state.
    let releaseCommitR25M4!: () => void;
    const commitGateR25M4 = new Promise<void>(resolve => { releaseCommitR25M4 = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        if (body.commit_staged_fits) {
          await commitGateR25M4;
          return new Response(JSON.stringify({ committed: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({ rolled_back: false, clean: false, unknown: true }), {
            status: 200, headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r25-m4-evicted',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const pendingR25M4 = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    useBrowserStore.setState({ analysisSampleCount: 4998 } as unknown as Partial<BrowserState>);
    releaseCommitR25M4();
    const msgR25M4 = await pendingR25M4;
    expect(msgR25M4).toMatch(/rollback could not be confirmed|resync/i);

    // Round 26 H1: fully superseded commit receipt (found:true, superseded:true, rolled_back:false)
    // STILL sends rollback_staged_fits so cancelled X is spliced out of Y's snapshot!
    let commitCallR26H1 = 0;
    const sentBodiesR26H1: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR26H1.push(body);
        if (body.commit_staged_fits) {
          commitCallR26H1 += 1;
          if (commitCallR26H1 === 1) throw new TypeError('lost ack');
          return new Response(JSON.stringify({ committed: false, still_current: false, superseded: true, partially_current: false, found: true, rolled_back: false }), {
            status: 200, headers: { 'Content-Type': 'application/json' },
          });
        }
        if (body.check_staged_commit_receipts) {
          return new Response(JSON.stringify({
            committed: false, still_current: false, superseded: true,
            partially_current: false, found: true, rolled_back: false, unknown: false,
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({
            rolled_back: false, clean: true, unknown: false, rolled_back_datasets: [], skipped_datasets: ['ds1'],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r26-h1-fullsup',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const msgR26H1 = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(sentBodiesR26H1.some(b => Array.isArray(b.rollback_staged_fits) && b.rollback_staged_fits[0] === 'sf-r26-h1-fullsup')).toBe(true);
    expect(msgR26H1).toMatch(/rolled back/i);

    // Round 26 M3: panelDisplayScope emits conjunctive filter_groups for mixed qualified + QNAME filters
    // even when the matching read is absent from activeReadKeys.
    const qualR = 'alignment-record:v1 ["lib1","r",0]';
    const scopeM3 = panelDisplayScope({
      chrom: 'chrS', start: 50000, end: 56000,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1', collapsed: false, subTracks: [] } as any],
      filteredReadIds: { ds1: new Set([qualR]) },
      jupyterReadFilter: { ds1: ['r_1'] },
      activeReadKeys: {},
    }, {}, 'ds1', { withFocus: false });
    expect(scopeM3.filter_groups).toEqual([[qualR], ['r_1']]);

    // Round 27 H2: interrupted commit where check_staged_commit_receipts returns never_committed:true
    // MUST STILL call rollback_staged_fits to atomically revoke the unconsumed handle so a delayed
    // in-flight commit can never publish after cancellation is reported.
    let commitCallsR27H2 = 0;
    const sentBodiesR27H2: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).includes('/api/cluster_all')) {
        sentBodiesR27H2.push(body);
        if (body.commit_staged_fits) {
          commitCallsR27H2 += 1;
          throw new TypeError('interrupted commit before lock');
        }
        if (body.check_staged_commit_receipts) {
          return new Response(JSON.stringify({
            committed: false, still_current: false, superseded: false,
            partially_current: false, found: false, rolled_back: false,
            never_committed: true, unknown: false,
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (body.rollback_staged_fits) {
          return new Response(JSON.stringify({
            rolled_back: false, never_committed: true, revoked: true, clean: true, unknown: false,
            rolled_back_datasets: [], skipped_datasets: [],
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r27-h2-revoke',
          results: { ds1: { assignments: { x: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [100],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const msgR27H2 = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(commitCallsR27H2).toBe(2);
    expect(sentBodiesR27H2.some(b => Array.isArray(b.rollback_staged_fits) && b.rollback_staged_fits[0] === 'sf-r27-h2-revoke')).toBe(true);
    expect(msgR27H2).toMatch(/rolled back/i);

    // Round 27 H2 + M2: rollbackCommittedStagedFits rejects non-mutating never_committed fallback
    // AND rejects finalized receipts (resolved: false).
    const { rollbackCommittedStagedFits } = await import('../api/clustering');
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (body.rollback_staged_fits) throw new TypeError('rollback transport failed');
      return new Response(JSON.stringify({
        committed: false, found: false, rolled_back: false, never_committed: true, unknown: false,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const rbNever = await rollbackCommittedStagedFits('chr1', 0, 1000, ['sf-never']);
    expect(rbNever.resolved).toBe(false);

    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      rolled_back: false, already_rolled_back: false, finalized: true, clean: false, unknown: false,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })));
    const rbFinalized = await rollbackCommittedStagedFits('chr1', 0, 1000, ['sf-fin']);
    expect(rbFinalized.resolved).toBe(false);
    expect(rbFinalized.finalized).toBe(true);
  });

  it('enforces exact subcluster IDs, sample-invariant full-run ordinary filters, and Copilot conjunctive split filters (Round 30 M1–M3)', async () => {
    const { clusterWindows } = await import('../utils/clusterTargets');
    const { panelDisplayScope } = await import('../utils/panelDisplayScope');
    const { useSplitPanelStore } = await import('../stores/splitPanelStore');

    // M1: Selecting or focusing clusters 1 & 2 from {"r": 0, "r_1": 1, "z": 2} must send exact_read_ids: true
    // and never admit unselected parent read "r" even when activeReadKeys includes "r".
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd', label: 'd', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'p-d', contentType: 'dataset', datasetId: 'd', stateKey: 'd', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['p-d']),
      clusterAssignments: { d: { r: 0, r_1: 1, z: 2 } },
      selectedClusters: { d: new Set([1, 2]) },
      clusterFocus: {},
      filteredReadIds: {},
      activeReadKeys: { d: { r: ['r'], r_1: ['r_1'], z: ['z'] } },
      activeReadIds: { d: ['r', 'r_1', 'z'] },
      clusterPreparationCount: null,
    });
    const selWin = clusterWindows(useBrowserStore.getState(), ['d']);
    expect(selWin).toHaveLength(1);
    expect(selWin[0].read_ids?.slice().sort()).toEqual(['r_1', 'z']);
    expect(selWin[0].exact_read_ids).toBe(true);

    useBrowserStore.setState({ selectedClusters: {}, clusterFocus: { d: new Set([1, 2]) } });
    const focScope = panelDisplayScope(useBrowserStore.getState() as never, {}, 'd');
    expect(focScope.read_ids?.slice().sort()).toEqual(['r_1', 'z']);
    const focWin = clusterWindows(useBrowserStore.getState(), ['d']);
    expect(focWin[0].read_ids?.slice().sort()).toEqual(['r_1', 'z']);
    expect(focWin[0].exact_read_ids).toBe(true);

    // M2: Full run only with ordinary filter read_0003 produces the exact same toolbar viewport scope
    // regardless of whether 0, 2, or 13 reads are loaded in activeReadKeys / activeReadIds.
    useBrowserStore.setState({
      clusterAssignments: {}, selectedClusters: {}, clusterFocus: {},
      filteredReadIds: { d: new Set(['read_0003']) },
      clusterPreparationCount: null,
    });
    const m2Payloads: unknown[] = [];
    for (const count of [0, 2, 13]) {
      const ids = Array.from({ length: count }, (_, i) => `read_${String(i + 1).padStart(4, '0')}`);
      useBrowserStore.setState({
        activeReadIds: { d: ids },
        activeReadKeys: { d: Object.fromEntries(ids.map(id => [id, [id]])) },
      });
      const wins = clusterWindows(useBrowserStore.getState(), ['d']);
      expect(wins).toHaveLength(1);
      m2Payloads.push({ read_ids: wins[0].read_ids, filter_groups: wins[0].filter_groups });
    }
    expect(m2Payloads[0]).toEqual(m2Payloads[1]);
    expect(m2Payloads[1]).toEqual(m2Payloads[2]);
    expect(m2Payloads[0]).toEqual({ read_ids: ['read_0003'], filter_groups: undefined });

    // M3: Copilot api_call POST /api/cluster_all preserves conjunctive split-panel filter_groups
    // even when activeReadKeys is empty and Full run only is selected.
    const qualZ = 'alignment-record:v1:deadbeef';
    useSplitPanelStore.setState({
      reads: {
        d: { state: 'frozen', ids: new Set(['z']) } as never,
      },
    });
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd', label: 'd', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{
        id: 'p-d', contentType: 'dataset', datasetId: 'd', stateKey: 'd', subTracks: [], collapsed: false,
        readSubset: { rule: { kind: 'custom' }, locus: { chrom: 'chrS', start: 50_000, end: 56_000 } },
      } as never],
      selectedDatasets: new Set(['p-d']),
      filteredReadIds: { d: new Set([qualZ]) },
      activeReadIds: { d: [] },
      activeReadKeys: {},
      clusterPreparationCount: null,
      clusterAssignments: {},
      selectedClusters: {},
      clusterFocus: {},
    });
    const capturedCopilotBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).includes('/api/cluster_all')) {
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        capturedCopilotBodies.push(body);
        return new Response(JSON.stringify({
          results: { d: { assignments: { [qualZ]: 0 } } },
          cluster_centroids: { 0: [1] },
          cluster_peak_widths: [200],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const m3Msg = await executeBrowserAction({
      type: 'api_call',
      method: 'POST',
      path: '/api/cluster_all',
      body: {
        dataset_ids: ['d'],
        peak_regions: [{ start: 50_100, end: 50_300, mode: 'accessibility' }],
        k: 2,
        method: 'kmeans',
      },
    } as never);
    useSplitPanelStore.setState({ reads: {} });
    expect(m3Msg).not.toMatch(/No reads pass/i);
    expect(capturedCopilotBodies).toHaveLength(1);
    const vps = capturedCopilotBodies[0].viewports as Array<{ filter_groups?: string[][] }>;
    expect(vps?.[0]?.filter_groups).toEqual([[qualZ], ['z']]);
  });

  it('preserves ordinary refill filter groups, multi-filter conjunctions, and qualified cluster selection with QNAME filter (Round 31 M5–M7)', async () => {
    const { clusterWindows, dynamicReassignWindows } = await import('../utils/clusterTargets');
    const { panelDisplayScope } = await import('../utils/panelDisplayScope');
    const { refillJobs, sendRefillPass } = await import('../features/clusterRefill/useClusterRefill');

    // M5: Focused refill with ordinary filter read_0003 sends filter_groups:[['read','read_0003']]
    // (matching Full run only so cluster 1 members read_0007..read_0010 are preserved).
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd', label: 'd', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'p-d', contentType: 'dataset', datasetId: 'd', stateKey: 'd', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['p-d']),
      filteredReadIds: { d: new Set(['read_0003']) },
      jupyterReadFilter: {},
      clusterAssignments: { d: { read_0003: 0, read_0007: 1, read_0008: 1 } },
      clusterFocus: { d: new Set([1]) },
      selectedClusters: {},
      clusterPatterns: { 0: [0], 1: [1] },
      clusterPeakRegions: [{ start: 50_100, end: 50_300, mode: 'accessibility' }],
      clusterLabelSpace: { d: 'fit-1' },
      clusterModelLabelSpace: 'fit-1',
      clusterModelSignature: 'sig-1',
      clusterRefill: true,
      clusterRefillMaxDistance: 1.0,
    });
    const jobs = refillJobs(useBrowserStore.getState(), {}, { ready: true, revision: 1 }, []);
    expect(jobs).toHaveLength(1);
    let sentRefillBody: Record<string, unknown> | null = null;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      sentRefillBody = init?.body ? JSON.parse(String(init.body)) : {};
      return new Response(JSON.stringify({ results: { d: { assignments: { read_0003: 0, read_0007: 1, read_0008: 1 } } } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    await sendRefillPass(useBrowserStore.getState(), jobs[0], new AbortController().signal, false);
    const refillVp = (sentRefillBody as { viewports?: Array<{ read_ids?: string[]; filter_groups?: string[][] }> } | null)?.viewports?.[0];
    expect(refillVp?.filter_groups).toEqual([['read_0003']]);
    expect(refillVp?.read_ids).toBeUndefined();

    // M6 / Round 34 H5: Two ordinary filters (panel r_1 AND notebook r_1_2) retain unexpanded
    // conjunctive filter_groups [['r_1'], ['r_1_2']] evaluated with single-level non-sibling matching.
    useBrowserStore.setState({
      filteredReadIds: { d: new Set(['r_1']) },
      jupyterReadFilter: { d: ['r_1_2'] },
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
    });
    const scM6 = panelDisplayScope(useBrowserStore.getState() as never, {}, 'd');
    expect(scM6.filter_groups).toEqual([['r_1'], ['r_1_2']]);
    const cwM6 = clusterWindows(useBrowserStore.getState(), ['d']);
    expect(cwM6[0].filter_groups).toEqual([['r_1'], ['r_1_2']]);
    const drM6 = dynamicReassignWindows(useBrowserStore.getState(), {}, ['d'], new Set(['d']));
    expect(drM6[0].filter_groups).toEqual([['r_1'], ['r_1_2']]);

    // M7: Selecting a qualified parent cluster while ordinary filter 'z' is active emits BOTH
    // exact selected qualified IDs and filter_groups:[['z']] rather than emptying read_ids to [].
    const qualZ = 'alignment-record:v1:deadbeef';
    useBrowserStore.setState({
      filteredReadIds: { d: new Set(['z']) },
      jupyterReadFilter: {},
      clusterAssignments: { d: { [qualZ]: 2, 'alignment-record:v1:other': 0 } },
      selectedClusters: { d: new Set([2]) },
      clusterFocus: {},
    });
    const cwM7 = clusterWindows(useBrowserStore.getState(), ['d']);
    expect(cwM7).toHaveLength(1);
    expect(cwM7[0].read_ids).toEqual([qualZ]);
    expect(cwM7[0].exact_read_ids).toBe(true);
    expect(cwM7[0].filter_groups).toEqual([['z']]);
  });

  it('Round 33 H2 & H4: clusterReads forwards lift_hap on haplotype panels and drops stale server responses without wiping assignments', async () => {
    useBrowserStore.setState({
      chrom: 'chrT', start: 1050, end: 1200,
      datasets: [{ id: 'lift_ds', name: 'lift_ds', data_type: 'bam_livelift' } as never],
      selectedDatasets: new Set(['p_mat']),
      panels: [
        { id: 'p_mat', contentType: 'dataset', datasetId: 'lift_ds', stateKey: 'lift_ds:MAT', liftHap: 'MAT', collapsed: false, subTracks: [] } as never,
      ],
      clusterAssignments: { 'lift_ds:MAT': { existing_r: 0 } },
      clusterPreparationCount: 100,
      peakRules: [{ id: 'acc', enabled: true } as never],
      peaksByRule: { acc: [{ start: 1060, end: 1100, index: 0, layer: 0 } as never] },
      selectedPeaks: new Set([0]),
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterFocus: {},
      selectedClusters: {},
    });
    const bodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      bodies.push(init?.body ? JSON.parse(String(init.body)) : {});
      return new Response(JSON.stringify({ results: {}, published: false, stale: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }));
    const res = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(res).toMatch(/changed while it ran/i);
    const sentVp = (bodies[0]?.viewports as Array<{ lift_hap?: string }> | undefined)?.[0];
    expect(sentVp?.lift_hap).toBe('MAT');
    // Stale response must leave existing assignments completely intact.
    expect(useBrowserStore.getState().clusterAssignments['lift_ds:MAT']).toEqual({ existing_r: 0 });
  });

  it('Round 34 H3, H4, H5, M1, M6, M7: transactional multi-round Copilot, haplotype pooling guard, non-sibling matching, exact preview, unionScope, and activeReadKeys', async () => {
    const { panelDisplayScope, assignmentsInScope, unionScope } = await import('../utils/panelDisplayScope');
    const { displayedScope } = await import('../utils/progressiveAnalysis');
    const { filterReadsByReadIdSet } = await import('../components/tracks/read-track/readFilter');

    // H3: 2-round MAT + PAT full-run where round 2 returns stale:true must leave ZERO partial Zustand mutations.
    useBrowserStore.setState({
      chrom: 'chrT', start: 1050, end: 1200,
      datasets: [{ id: 'd_hap', name: 'd_hap', data_type: 'bam_livelift' } as never],
      selectedDatasets: new Set(['p_mat', 'p_pat']),
      panels: [
        { id: 'p_mat', contentType: 'dataset', datasetId: 'd_hap', stateKey: 'd_hap:MAT', liftHap: 'MAT', collapsed: false, subTracks: [] } as never,
        { id: 'p_pat', contentType: 'dataset', datasetId: 'd_hap', stateKey: 'd_hap:PAT', liftHap: 'PAT', collapsed: false, subTracks: [] } as never,
      ],
      clusterAssignments: { 'd_hap:MAT': { old_m: 0 }, 'd_hap:PAT': { old_p: 1 } },
      clusterPreparationCount: 100,
      peakRules: [{ id: 'acc', enabled: true } as never],
      peaksByRule: { acc: [{ start: 1060, end: 1100, index: 0, layer: 0 } as never] },
      selectedPeaks: new Set([0]),
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterFocus: {},
      selectedClusters: {},
    });
    let callIdx = 0;
    const rbCalls: string[][] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (body.rollback_staged_fits) {
        rbCalls.push(body.rollback_staged_fits);
        return new Response(JSON.stringify({ rolled_back: false, revoked: true, clean: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      callIdx += 1;
      if (callIdx === 1) {
        return new Response(JSON.stringify({
          staged_fit_id: 'sf-r34-r1',
          results: { 'd_hap:MAT': { assignments: { new_m: 0 } } },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ results: {}, published: false, stale: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const h3Msg = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(h3Msg).toMatch(/changed while it ran/i);
    expect(useBrowserStore.getState().clusterAssignments['d_hap:MAT']).toEqual({ old_m: 0 });
    expect(useBrowserStore.getState().clusterAssignments['d_hap:PAT']).toEqual({ old_p: 1 });
    expect(rbCalls).toContainEqual(['sf-r34-r1']);

    // H4: Pooling haplotypes while a full-run MAT clustering is in flight drops the MAT-only result.
    useBrowserStore.setState({
      selectedDatasets: new Set(['p_mat']),
      panels: [
        { id: 'p_mat', contentType: 'dataset', datasetId: 'd_hap', stateKey: 'd_hap:MAT', liftHap: 'MAT', collapsed: false, subTracks: [] } as never,
      ],
      clusterAssignments: {},
    });
    let releaseMat!: () => void;
    const matGate = new Promise<void>(r => { releaseMat = r; });
    const h4Rb: string[][] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (body.rollback_staged_fits) {
        h4Rb.push(body.rollback_staged_fits);
        return new Response(JSON.stringify({ rolled_back: false, revoked: true, clean: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      await matGate;
      return new Response(JSON.stringify({
        staged_fit_id: 'sf-r34-h4',
        results: { 'd_hap:MAT': { assignments: { mat_read: 3 } } },
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const h4Pending = executeBrowserAction({ type: 'cluster_selected_peaks' });
    await new Promise(r => setTimeout(r, 15));
    // Simulate pooling haplotypes (liftHap removed while keeping stateKey).
    useBrowserStore.setState({
      panels: [
        { id: 'p_mat', contentType: 'dataset', datasetId: 'd_hap', stateKey: 'd_hap:MAT', collapsed: false, subTracks: [] } as never,
      ],
    });
    releaseMat();
    const h4Msg = await h4Pending;
    expect(h4Msg).toMatch(/haplotype changed/i);
    expect(useBrowserStore.getState().clusterAssignments['d_hap:MAT']).toBeUndefined();
    expect(h4Rb).toContainEqual(['sf-r34-h4']);

    // H5: Single numeric-suffix ordinary filter read_0014 matches read_0014 and base read, NEVER sibling read_0015.
    const rowsH5 = [{ id: 'read' }, { id: 'read_0014' }, { id: 'read_0015' }];
    expect(filterReadsByReadIdSet(rowsH5, new Set(['read_0014'])).map(r => r.id)).toEqual(['read', 'read_0014']);

    // M1: Exact displayedScope excludes unselected siblings r and r_2.
    expect(displayedScope(['r', 'r_1', 'r_2'], ['r_1', 'z'], undefined, true)).toEqual(['r_1']);

    // M6: unionScope preserves conjunctive filter_groups and mixed exact/ordinary disjunctions (never `{}`).
    const scA: import('../utils/panelDisplayScope').PanelScope = { filter_groups: [['r'], ['r_1_2']] };
    const scB: import('../utils/panelDisplayScope').PanelScope = { filter_groups: [['r'], ['r_1_2']] };
    const uSame = unionScope([scA, scB]);
    expect(assignmentsInScope({ r: 0, r_1: 1, r_2: 2, z: 3 }, uSame)).toEqual({ r_1: 1 });
    const uMixed = unionScope([{ read_ids: ['r_1'], exact_read_ids: true }, { read_ids: ['z'] }]);
    expect(assignmentsInScope({ r: 0, r_1: 1, r_2: 2, z: 3 }, uMixed)).toEqual({ r_1: 1, z: 3 });

    // M7: panelDisplayScope + assignmentsInScope with activeReadKeys retains qualified assignment under ordinary filter.
    const qId = 'alignment-record:v1:qual001';
    const scM7 = panelDisplayScope({
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds_q', stateKey: 'ds_q' } as never],
      chrom: 'chr1', start: 0, end: 1000,
      filteredReadIds: { ds_q: new Set(['readX']) },
      clusterFocus: { ds_q: new Set([0]) },
      clusterAssignments: { ds_q: { [qId]: 0 } },
      activeReadKeys: { ds_q: { [qId]: [qId, 'readX'] } },
    }, {}, 'ds_q');
    expect(assignmentsInScope({ [qId]: 0 }, scM7)).toEqual({ [qId]: 0 });
  });

  it('Round 35 H3, H5, H6, H7, M2, M3, M5, M7, M8, M9, L1: scope preservation, exact Copilot, graph routing, meta-locus refill, and staging limits', async () => {
    const {
      assignmentsInScope,
      compileScopeMatcher,
      datasetDisplayScopes,
      inScope,
      panelDisplayScope,
      unionScope,
    } = await import('../utils/panelDisplayScope');
    const { clusterWindows, windowReadIds } = await import('../utils/clusterTargets');
    const { variantScanTarget } = await import('../features/variants/scanTarget');
    const { footprintSource } = await import('../utils/footprintSource');
    const { nucObservations } = await import('../features/nucleosomes/planner');
    const { destinationAssignments } = await import('../features/graphPanel/graphCluster');
    const { fitAssignments, bindDynamicAddedOwner } = await import('../features/clusterRefill/clusterRefill');

    // H5: matchesCompiledScope enforces exact parent membership even when filter_groups exist.
    const h5Scope: import('../utils/panelDisplayScope').PanelScope = {
      read_ids: ['r_1'],
      exact_read_ids: true,
      filter_groups: [['r'], ['r_1']],
    };
    expect(inScope(h5Scope, 'r_1')).toBe(true);
    expect(inScope(h5Scope, 'r')).toBe(false);
    expect(destinationAssignments(
      { stateKey: 'p1', observations: ['obs1'], panelId: 'p1', scope: ['r_1'], panelScope: h5Scope },
      { obs1: { assignments: { r: 0, r_1: 1 } } },
    )).toEqual({ r_1: 1 });

    // H6: Single numeric-suffix filter r_1 and multi-group filter_groups stay restricted across analysis consumers.
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd6', label: 'd6', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'p6', contentType: 'dataset', datasetId: 'd6', stateKey: 'd6', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['p6']),
      filteredReadIds: { d6: new Set(['r_1']) },
      jupyterReadFilter: {},
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
    });
    const stH6 = useBrowserStore.getState();
    const vt = variantScanTarget(stH6, 'd6', 'p6');
    expect(vt.readIds).toEqual(['r_1']);
    expect(vt.panelKey).toBe('d6');
    const fpSrc = footprintSource(stH6, {
      id: 'g1', name: 'g1', sourceIndex: -1, sourceDatasetId: 'd6', sourceViewKey: 'd6',
      referenceChrom: 'chrS', referenceAbsStart: 50_500, referenceAbsEnd: 50_600,
    } as never, ['d6']);
    expect(fpSrc.readIdsByDataset).toEqual({ d6: ['r_1'] });
    const nucObs = nucObservations(stH6);
    expect(nucObs[0]?.readIds).toEqual(['r_1']);
    expect(windowReadIds({ filter_groups: [['r'], ['r_1_2']] })).toEqual(['r_1']);
    expect(windowReadIds({ filter_groups: [['r_1'], ['r_1_2']] })).toEqual(['r_1', 'r_1_2']);

    // H7: Displayed-only Copilot clustering enforces exact_read_ids on displayedScope (never admits siblings r / r_2).
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd7', label: 'd7', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'p7', contentType: 'dataset', datasetId: 'd7', stateKey: 'd7', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['p7']),
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterAssignments: { d7: { r: 0, r_1: 1, r_2: 2 } },
      clusterFocus: { d7: new Set([1]) },
      selectedClusters: {},
      clusterPreparationCount: 0,
      activeReadIds: { d7: ['r', 'r_1', 'r_2'] },
      activeReadKeys: { d7: { r: ['r'], r_1: ['r_1'], r_2: ['r_2'] } },
      readTrackStatus: { d7: { loading: false, stale: false, fetchFailed: false, zoomedOut: false, chrom: 'chrS', start: 50_000, end: 56_000, displayed: 3, working: 3 } as never },
      peakRules: [{ id: 'acc', enabled: true } as never],
      peaksByRule: { acc: [{ index: 0, start: 50_100, end: 50_300, layer: 0 } as never] },
      selectedPeaks: new Set([0]),
    });
    const h7Bodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).includes('/api/cluster_all')) {
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        h7Bodies.push(body);
        if (body.commit_staged_fits) return new Response(JSON.stringify({ committed: true }), { status: 200 });
        if (body.finalize_staged_fits) return new Response(JSON.stringify({ finalized: true }), { status: 200 });
        return new Response(JSON.stringify({
          results: { d7: { assignments: { r_1: 0 } } },
          cluster_patterns: { 0: [1] },
          staged_fit_id: 'sf-r35-h7',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    await executeBrowserAction({ type: 'cluster_selected_peaks' });
    const h7Fit = h7Bodies.find(b => Array.isArray(b.viewports));
    expect((h7Fit?.viewports as Array<{ read_ids?: string[]; exact_read_ids?: boolean }>)?.[0]?.read_ids).toEqual(['r_1']);
    expect((h7Fit?.viewports as Array<{ read_ids?: string[]; exact_read_ids?: boolean }>)?.[0]?.exact_read_ids).toBe(true);

    // M2: datasetDisplayScopes carries complete readScopes (filter_groups & exact_read_ids) for annotation clustering.
    const m2Scopes = datasetDisplayScopes({
      panels: [
        { id: 'pa', contentType: 'dataset', datasetId: 'dm2', stateKey: 'dm2' } as never,
        { id: 'pb', contentType: 'dataset', datasetId: 'dm2', stateKey: 'dm2:copy' } as never,
      ],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: { dm2: new Set(['r']), 'dm2:copy': new Set(['r']) },
      jupyterReadFilter: { dm2: ['r_1_2'] },
    }, {}, { dm2: ['dm2', 'dm2:copy'] });
    expect(m2Scopes.readScopes.dm2?.filter_groups).toEqual([['r'], ['r_1_2']]);
    const m2Exact = datasetDisplayScopes({
      panels: [{ id: 'pe', contentType: 'dataset', datasetId: 'dm2e', stateKey: 'dm2e' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: {},
      clusterAssignments: { dm2e: { r: 0, r_1: 1 } },
      clusterFocus: { dm2e: new Set([0]) },
    }, {}, { dm2e: ['dm2e'] });
    expect(m2Exact.readScopes.dm2e).toEqual({ read_ids: ['r'], exact_read_ids: true });

    // M3: Linked source destination (keyBy: 'qname') honors grouped panelScope and exclude_read_ids.
    const m3Source = destinationAssignments(
      {
        stateKey: 'src', observations: ['obs1'], panelId: 'psrc', scope: null, keyBy: 'qname',
        panelScope: { filter_groups: [['r_1', 'z']], exclude_read_ids: ['z'] },
      },
      { obs1: { assignments: { r_1: 1, r_2: 2, z: 3 } } },
    );
    expect(m3Source).toEqual({ r_1: 1 });

    // M5: unionScope preserves/merges alias_keys across identical/simple scopes.
    const qAlias = 'alignment-record:v1:alias01';
    const scAlias1: import('../utils/panelDisplayScope').PanelScope = {
      read_ids: ['readX'],
      alias_keys: { [qAlias]: [qAlias, 'readX'] },
    };
    const scAlias2: import('../utils/panelDisplayScope').PanelScope = {
      read_ids: ['readX'],
      alias_keys: { [qAlias]: [qAlias, 'readX'] },
    };
    const uAlias = unionScope([scAlias1, scAlias2]);
    expect(assignmentsInScope({ [qAlias]: 0, other: 1 }, uAlias)).toEqual({ [qAlias]: 0 });

    // M7: Mixed qualified filter + exact focus keeps focus as exact read_ids and user filter in filter_groups.
    const scM7Fix = panelDisplayScope({
      panels: [{ id: 'pm7', contentType: 'dataset', datasetId: 'dm7', stateKey: 'dm7' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: { dm7: new Set(['alignment-record:001', 'r_1']) },
      clusterAssignments: { dm7: { r: 0, r_1: 1 } },
      clusterFocus: { dm7: new Set([0]) },
    }, {}, 'dm7');
    expect(scM7Fix.read_ids).toEqual(['r']);
    expect(scM7Fix.exact_read_ids).toBe(true);
    expect(scM7Fix.filter_groups).toEqual([['alignment-record:001', 'r_1']]);
    expect(inScope(scM7Fix, 'r')).toBe(true);
    expect(inScope(scM7Fix, 'r_1')).toBe(false);
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm7', label: 'dm7', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'pm7', contentType: 'dataset', datasetId: 'dm7', stateKey: 'dm7', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['pm7']),
      filteredReadIds: { dm7: new Set(['alignment-record:001', 'r_1']) },
      clusterAssignments: { dm7: { r: 0, r_1: 1 } },
      clusterFocus: { dm7: new Set([0]) },
      selectedClusters: {},
    });
    const cwM7Fix = clusterWindows(useBrowserStore.getState(), ['dm7']);
    expect(cwM7Fix[0]?.read_ids).toEqual(['r']);
    expect(cwM7Fix[0]?.exact_read_ids).toBe(true);
    expect(cwM7Fix[0]?.filter_groups).toEqual([['alignment-record:001', 'r_1']]);

    // M8: Meta-locus refill preserves clusterDynamicAdded ownership (never promotes pan labels) and rejects stale responses.
    const { useMetaLocusStore, refillWorkspace } = await import('../features/metaLocus/metaLocusStore');
    const liveMapM8: Record<string, number> = { a: 0, b: 1, pan: 1 };
    const dynMapM8: Record<string, number> = { pan: 1 };
    bindDynamicAddedOwner(dynMapM8, liveMapM8);
    useBrowserStore.setState({
      clusterAssignments: { dm8: liveMapM8 },
      clusterDynamicAdded: { dm8: dynMapM8 },
      clusterModelSignature: 'sig-m8',
      clusterModelLabelSpace: 'ls-m8',
      activeClusterTreeNodeId: 'root-m8',
      panels: [{ id: 'pm8', contentType: 'dataset', datasetId: 'dm8', stateKey: 'dm8' } as never],
    } as never);
    useMetaLocusStore.setState({
      status: { pool_id: 'pool-m8', status: 'ready' } as never,
      busy: false,
      error: null,
    });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/refill')) {
        return new Response(JSON.stringify({
          assignments: { dm8: { c: 1 } },
          per_cluster: [],
          scanned: 1,
          view: null,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    await refillWorkspace();
    const afterM8 = useBrowserStore.getState();
    expect(afterM8.clusterAssignments.dm8).toEqual({ a: 0, b: 1, pan: 1, c: 1 });
    // Serialized fitAssignments MUST still exclude transient `pan` while keeping `c`!
    expect(fitAssignments(afterM8.clusterAssignments, {}, afterM8.clusterDynamicAdded).dm8).toEqual({ a: 0, b: 1, c: 1 });

    // M8 stale response: replacing clusterAssignments while refill is in flight discards the old refill.
    let releaseStaleRefill!: () => void;
    const staleWait = new Promise<void>(resolve => { releaseStaleRefill = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/refill')) {
        await staleWait;
        return new Response(JSON.stringify({
          assignments: { dm8: { stale_c: 1 } },
          per_cluster: [],
          scanned: 1,
          view: null,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    const refillPending = refillWorkspace();
    await new Promise(r => setTimeout(r, 10));
    useBrowserStore.setState({ clusterAssignments: { dm8: { fresh_fit: 0 } } });
    releaseStaleRefill();
    await refillPending;
    expect(useBrowserStore.getState().clusterAssignments.dm8).toEqual({ fresh_fit: 0 });

    // M9: Graph routing compiles destination scope once per loop (linear, not quadratic in membership size).
    let iterCount = 0;
    const exactIds = Array.from({ length: 400 }, (_, i) => `m_${i}`);
    const trackedExact = Object.assign([...exactIds], {
      [Symbol.iterator]() {
        iterCount += 1;
        return Array.prototype[Symbol.iterator].call(this);
      },
    });
    const obsAssign = Object.fromEntries(exactIds.map((id, i) => [id, i % 2]));
    const routedM9 = destinationAssignments(
      {
        stateKey: 'pm9', observations: ['obsM9'], panelId: 'pm9', scope: null,
        panelScope: { read_ids: trackedExact, exact_read_ids: true },
      },
      { obsM9: { assignments: obsAssign } },
    );
    expect(Object.keys(routedM9)).toHaveLength(400);
    expect(iterCount).toBeLessThanOrEqual(3);
    expect(compileScopeMatcher({ read_ids: ['a'], exact_read_ids: true })('a')).toBe(true);

    // L1: Full-run Copilot enforces 128-round preflight before issuing requests (and does not recommend "Full run only").
    const manyPanels = Array.from({ length: 129 }, (_, i) => ({
      id: `pl1-${i}`, contentType: 'dataset', datasetId: 'dl1', stateKey: `dl1:c${i}`, subTracks: [], collapsed: false,
    }));
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dl1', label: 'dl1', color: '#4c78a8', data_type: 'bam' } as never],
      panels: manyPanels as never,
      selectedDatasets: new Set(manyPanels.map(p => p.id)),
      filteredReadIds: {},
      clusterPreparationCount: null,
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
      peakRules: [{ id: 'acc', enabled: true } as never],
      peaksByRule: { acc: [{ index: 0, start: 50_100, end: 50_300, layer: 0 } as never] },
      selectedPeaks: new Set([0]),
    });
    const fetchSpyL1 = vi.fn();
    vi.stubGlobal('fetch', fetchSpyL1);
    const l1Msg = await executeBrowserAction({ type: 'cluster_selected_peaks' });
    expect(l1Msg).toMatch(/128 rounds/);
    expect(l1Msg).not.toMatch(/Full run only/i);
    expect(fetchSpyL1).not.toHaveBeenCalled();
  });

  it('Round 36 H4, H5, H6, H7, M3, M4, M5, M8, L1: union exclusions, exact focus+selection, non-sibling displayedScope, disjoint windowReadIds, qualified aliases, and meta-locus resample race', async () => {
    const {
      assignmentsInScope,
      inScope,
      panelDisplayScope,
      unionScope,
    } = await import('../utils/panelDisplayScope');
    const { clusterWindows, windowReadIds } = await import('../utils/clusterTargets');
    const { variantScanTarget } = await import('../features/variants/scanTarget');
    const { displayedScope } = await import('../utils/progressiveAnalysis');
    const { destinationAssignments } = await import('../features/graphPanel/graphCluster');

    // H4: unionScope preserves branch-specific exclusions with numeric aliases and unrestricted panels.
    const uExcl1 = unionScope([{ exclude_read_ids: ['r'] }, { read_ids: ['r_1'] }]);
    expect(inScope(uExcl1, 'r')).toBe(true);
    expect(inScope(uExcl1, 'r_1')).toBe(true);
    expect(inScope(uExcl1, 'r_2')).toBe(false);
    expect(inScope(uExcl1, 'z')).toBe(true);
    const uExcl2 = unionScope([{ read_ids: ['r_1'], exclude_read_ids: ['r_1'] }, { read_ids: ['z'] }]);
    expect(inScope(uExcl2, 'r')).toBe(true);
    expect(inScope(uExcl2, 'r_1')).toBe(false);
    expect(inScope(uExcl2, 'z')).toBe(true);

    // H5: Cluster selection alongside exact focus + filter_groups intersects with exact focus (never admits r_1).
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh5', label: 'dh5', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'ph5', contentType: 'dataset', datasetId: 'dh5', stateKey: 'dh5', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['ph5']),
      filteredReadIds: { dh5: new Set(['alignment-record:1', 'r_1']) },
      clusterAssignments: { dh5: { r: 0, r_1: 1 } },
      clusterFocus: { dh5: new Set([0]) },
      selectedClusters: { dh5: new Set([0, 1]) },
    });
    const cwH5 = clusterWindows(useBrowserStore.getState(), ['dh5']);
    expect(cwH5[0]?.read_ids).toEqual(['r']);
    expect(cwH5[0]?.exact_read_ids).toBe(true);
    expect(cwH5[0]?.filter_groups).toEqual([['alignment-record:1', 'r_1']]);

    // H6: Ordinary displayedScope uses single-level non-sibling matching (excludes sibling r_2 under filter r_1).
    expect(displayedScope(['r', 'r_1', 'r_2'], ['r_1'], undefined, false)).toEqual(['r', 'r_1']);

    // H7: Disjoint ordinary filter_groups produce empty read_ids (never substitute one group!), and exact+groups intersects.
    expect(windowReadIds({ filter_groups: [['r_1'], ['z']] })).toEqual([]);
    expect(windowReadIds({ read_ids: ['r', 'z'], exact_read_ids: true, filter_groups: [['r']] })).toEqual(['r']);
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh7', label: 'dh7', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'ph7', contentType: 'dataset', datasetId: 'dh7', stateKey: 'dh7', subTracks: [], collapsed: false } as never],
      selectedDatasets: new Set(['ph7']),
      filteredReadIds: { dh7: new Set(['r_1']) },
      jupyterReadFilter: { dh7: ['z'] },
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
    });
    const vtDisjoint = variantScanTarget(useBrowserStore.getState(), 'dh7', 'ph7');
    expect(vtDisjoint.readIds).toBeUndefined();
    expect(vtDisjoint.filterGroups).toEqual([['r_1'], ['z']]);

    // M3: First fit (no prior clusterAssignments) still attaches activeReadKeys qualified aliases.
    const qualFirst = 'alignment-record:v1:firstfit';
    const scM3First = panelDisplayScope({
      panels: [{ id: 'pm3', contentType: 'dataset', datasetId: 'dm3', stateKey: 'dm3' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: { dm3: new Set(['r_1']) },
      clusterAssignments: {},
      activeReadKeys: { dm3: { [qualFirst]: [qualFirst, 'r_1'] } },
    }, {}, 'dm3');
    expect(scM3First.alias_keys).toEqual({ [qualFirst]: [qualFirst, 'r_1'] });
    expect(assignmentsInScope({ [qualFirst]: 0 }, scM3First)).toEqual({ [qualFirst]: 0 });

    // M4: keyBy:'qname' enforces record-key exclusions BEFORE positive QNAME fallback.
    const rkExcl = 'lift-record:v1 ["d","m1","rec1:0"]';
    const aidExcl = 'lift-cohort:v1 ["d","m1","rec1:0",0,"primary"]';
    expect(destinationAssignments(
      {
        stateKey: 'src-m4', observations: ['obs1'], panelId: 'psrc-m4', scope: null, keyBy: 'qname',
        panelScope: { exclude_read_ids: [rkExcl] },
      },
      { obs1: { assignments: { [aidExcl]: 0 } } },
    )).toEqual({});

    // M5: Mixed qualified routing with 400 opaque IDs + unverifiable ordinary group iterates O(1) times and refuses unverifiable reads.
    let m5Iter = 0;
    const qual400 = Array.from({ length: 400 }, (_, i) => `alignment-record:v1:q_${i}`);
    const trackedQ = Object.assign([...qual400], {
      [Symbol.iterator]() {
        m5Iter += 1;
        return Array.prototype[Symbol.iterator].call(this);
      },
    });
    const m5Assign = Object.fromEntries(qual400.map((id, i) => [id, i % 2]));
    const m5Routed = destinationAssignments(
      {
        stateKey: 'pm5', observations: ['obsM5'], panelId: 'pm5', scope: null,
        panelScope: { filter_groups: [trackedQ, ['wanted']] },
      },
      { obsM5: { assignments: m5Assign } },
    );
    expect(m5Routed).toEqual({});
    expect(m5Iter).toBeLessThanOrEqual(3);

    // M8: Meta-locus refill delayed past a newer resample(2) is discarded without reverting generation.
    const { useMetaLocusStore, refillWorkspace, resample } = await import('../features/metaLocus/metaLocusStore');
    useBrowserStore.setState({
      clusterAssignments: { dm8b: { a: 0 } },
      clusterModelSignature: 'sig-m8b',
      clusterModelLabelSpace: 'ls-m8b',
      activeClusterTreeNodeId: 'root-m8b',
      panels: [{ id: 'pm8b', contentType: 'dataset', datasetId: 'dm8b', stateKey: 'dm8b' } as never],
    } as never);
    useMetaLocusStore.setState({
      status: { pool_id: 'pool-m8b', status: 'ready' } as never,
      view: { generation: 10, seed: 1, count: 100, shown: 100, extra_count: 0 } as never,
      seed: 1,
      busy: false,
      error: null,
    });
    let releaseOldRefill!: () => void;
    const oldRefillGate = new Promise<void>(resolve => { releaseOldRefill = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/refill')) {
        await oldRefillGate;
        return new Response(JSON.stringify({
          assignments: { dm8b: { old: 1 } },
          per_cluster: [],
          scanned: 1,
          view: { generation: 11, seed: 1, count: 100, shown: 100, extra_count: 1 },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (String(url).includes('/view')) {
        return new Response(JSON.stringify({
          generation: 12, seed: 2, count: 100, shown: 100, extra_count: 0,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    const pendingRefill = refillWorkspace();
    await new Promise(r => setTimeout(r, 10));
    await resample(2);
    expect(useMetaLocusStore.getState().view?.generation).toBe(12);
    releaseOldRefill();
    await pendingRefill;
    expect(useMetaLocusStore.getState().view?.generation).toBe(12);
    expect(useBrowserStore.getState().clusterAssignments.dm8b).toEqual({ a: 0 });

    // L1: Displayed-only 2-round Copilot revokes round 1's staged handle when round 2 throws.
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dl1b', label: 'dl1b', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [
        { id: 'pl1a', contentType: 'dataset', datasetId: 'dl1b', stateKey: 'dl1b', subTracks: [], collapsed: false } as never,
        { id: 'pl1b', contentType: 'dataset', datasetId: 'dl1b', stateKey: 'dl1b:copy', subTracks: [], collapsed: false } as never,
      ],
      selectedDatasets: new Set(['pl1a', 'pl1b']),
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterPreparationCount: 0,
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
      activeReadIds: { dl1b: ['r_1'], 'dl1b:copy': ['z'] },
      activeReadKeys: { dl1b: { r_1: ['r_1'] }, 'dl1b:copy': { z: ['z'] } },
      readTrackStatus: {
        dl1b: { loading: false, stale: false, fetchFailed: false, zoomedOut: false, chrom: 'chrS', start: 50_000, end: 56_000, displayed: 1, working: 1 } as never,
        'dl1b:copy': { loading: false, stale: false, fetchFailed: false, zoomedOut: false, chrom: 'chrS', start: 50_000, end: 56_000, displayed: 1, working: 1 } as never,
      },
      peakRules: [{ id: 'acc', enabled: true } as never],
      peaksByRule: { acc: [{ index: 0, start: 50_100, end: 50_300, layer: 0 } as never] },
      selectedPeaks: new Set([0]),
    });
    let l1Round = 0;
    const l1RolledBack: string[][] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (body.rollback_staged_fits) {
        l1RolledBack.push(body.rollback_staged_fits);
        return new Response(JSON.stringify({ rolled_back: false, revoked: true, clean: true }), { status: 200 });
      }
      l1Round += 1;
      if (l1Round === 1) {
        return new Response(JSON.stringify({
          results: { dl1b: { assignments: { r_1: 0 } } },
          staged_fit_id: 'sf-l1-r1',
        }), { status: 200 });
      }
      throw new Error('round 2 boom');
    }));
    await expect(executeBrowserAction({ type: 'cluster_selected_peaks' })).rejects.toThrow(/round 2 boom/);
    expect(l1RolledBack).toContainEqual(['sf-l1-r1']);
  });

  it('Round 37 H4, H7, H8, H9, M4, M5, M8, M9, M10: mounted useSnpScan scope, exact lifted displayedScope, disjoint qualified windowReadIds, provisional filter_groups omission, equivalentClustering notebook check, unionScope exact child restore, openMetaLocus race, mixed direct qualified group, and exact-parent cluster selection', async () => {
    const { panelDisplayScope, assignmentsInScope, unionScope, compileScopeMatcher, datasetDisplayScopes } = await import('../utils/panelDisplayScope');
    const { clusterWindows, windowReadIds } = await import('../utils/clusterTargets');
    const { displayedScope } = await import('../utils/progressiveAnalysis');
    const { footprintSource } = await import('../utils/footprintSource');
    const { nucObservations } = await import('../features/nucleosomes/planner');
    const { variantScanTarget } = await import('../features/variants/scanTarget');
    const { clientScanKey, useSnpScan } = await import('../features/variants/useSnpScan');

    // H4: clientScanKey differentiates exactReadIds and filterGroups, and mounted useSnpScan forwards both!
    const baseParams = { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const };
    const kOrd = clientScanKey({ datasetId: 'ds', chrom: 'chr1', start: 0, end: 100, readIds: ['r_1'], panelKey: 'ds' }, baseParams, false);
    const kExact = clientScanKey({ datasetId: 'ds', chrom: 'chr1', start: 0, end: 100, readIds: ['r_1'], exactReadIds: true, panelKey: 'ds' }, baseParams, false);
    const kGrp = clientScanKey({ datasetId: 'ds', chrom: 'chr1', start: 0, end: 100, filterGroups: [['r_1'], ['r_2']], panelKey: 'ds' }, baseParams, false);
    expect(kOrd).not.toBe(kExact);
    expect(kOrd).not.toBe(kGrp);
    expect(kExact).not.toBe(kGrp);

    const React = await import('react');
    const { createRoot } = await import('react-dom/client');
    const { act } = await import('react');
    const capturedSnpBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).includes('/api/variants/snps')) {
        capturedSnpBodies.push(init?.body ? JSON.parse(String(init.body)) : {});
        return new Response(JSON.stringify({
          scan_key: 'sk-h4', dataset_id: 'dh4', region: { chrom: 'chrS', start: 50_000, end: 56_000 },
          params: baseParams, mode: 'basecall', chemistry: 'test', reference: 'none',
          n_reads: 1, median_depth: 1, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh4', label: 'dh4', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'ph4', contentType: 'dataset', datasetId: 'dh4', stateKey: 'dh4' } as never],
      filteredReadIds: { dh4: new Set(['r_1']) },
      jupyterReadFilter: { dh4: ['r_2'] },
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
    } as never);
    let runScanFn: (() => void) | null = null;
    let observedTarget: unknown = null;
    let observedScanKey = '';
    function Harness() {
      const { scanNow, target, scanKey } = useSnpScan({ datasetId: 'dh4', params: baseParams, autoScan: false, active: true });
      runScanFn = scanNow;
      observedTarget = target;
      observedScanKey = scanKey;
      return null;
    }
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(React.createElement(Harness)); });
    const firstKey = observedScanKey;
    expect((observedTarget as { filterGroups?: string[][] })?.filterGroups).toEqual([['r_1'], ['r_2']]);
    await act(async () => { runScanFn?.(); await new Promise(r => setTimeout(r, 15)); });
    expect(capturedSnpBodies.length).toBeGreaterThanOrEqual(1);
    expect(capturedSnpBodies.at(-1)?.filter_groups).toEqual([['r_1'], ['r_2']]);
    // Now switch to exact focus scope and verify exact_read_ids: true is sent and scanKey changes!
    useBrowserStore.setState({
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterAssignments: { dh4: { r_1: 0, r: 1 } },
      clusterFocus: { dh4: new Set([0]) },
    } as never);
    await act(async () => {});
    expect(observedScanKey).not.toBe(firstKey);
    expect((observedTarget as { exactReadIds?: boolean })?.exactReadIds).toBe(true);
    await act(async () => { runScanFn?.(); await new Promise(r => setTimeout(r, 15)); });
    expect(capturedSnpBodies.at(-1)?.exact_read_ids).toBe(true);
    expect(capturedSnpBodies.at(-1)?.read_ids).toEqual(['r_1']);
    await act(async () => { root.unmount(); });
    host.remove();

    // H7: displayedScope(..., exact=true) rejects sibling linear lifted placement chain1 when focused on chain0
    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    expect(displayedScope([c0, c1], [c0], { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] }, true)).toEqual([c0]);
    expect(displayedScope([c0, c1], [rk], { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] }, true)).toEqual([c0, c1]);

    // H8: windowReadIds returns [] for disjoint pure-qualified sets; footprintSource & nucObservations carry structured scope
    const qA = 'alignment-record:v1:A';
    const qB = 'alignment-record:v1:B';
    expect(windowReadIds({ read_ids: [qA], exact_read_ids: true, filter_groups: [[qB]] })).toEqual([]);
    expect(windowReadIds({ filter_groups: [[qA], [qB]] })).toEqual([]);
    const stH8 = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh8', label: 'dh8', color: '#4c78a8', data_type: 'bam' }],
      panels: [{ id: 'ph8', contentType: 'dataset', datasetId: 'dh8', stateKey: 'dh8' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dh8: new Set(['r_1']) },
      jupyterReadFilter: { dh8: ['r_2'] },
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
      selectedFootprints: [],
    } as never;
    const fpH8 = footprintSource(stH8, { sourceIndex: -1, sourceDatasetId: 'dh8', referenceChrom: 'chrS', referenceAbsStart: 50_100, referenceAbsEnd: 50_300 } as never, ['dh8']);
    expect(fpH8.readScopesByDataset?.dh8?.filter_groups).toEqual([['r_1'], ['r_2']]);
    const nucH8 = nucObservations(stH8);
    expect(nucH8[0].readScope?.filter_groups).toEqual([['r_1'], ['r_2']]);

    // H9: panelDisplayScope omits provisional read_ids when ordinary filter_groups is active, preserving 'r';
    // matchesCompiledScope enforces read_ids alongside filter_groups even when !exact_read_ids
    const scH9 = panelDisplayScope({
      panels: [{ id: 'ph9', contentType: 'dataset', datasetId: 'dh9', stateKey: 'dh9' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: { dh9: new Set(['r_1', 'z']) },
      jupyterReadFilter: { dh9: ['r_2', 'z'] },
      clusterAssignments: {},
    }, {}, 'dh9');
    expect(scH9.filter_groups).toEqual([['r_1', 'z'], ['r_2', 'z']]);
    expect(scH9.read_ids).toBeUndefined();
    expect(assignmentsInScope({ r: 0, r_1: 0, r_2: 0, z: 1 }, scH9)).toEqual({ r: 0, z: 1 });
    const ddsH9 = datasetDisplayScopes({
      panels: [{ id: 'ph9', contentType: 'dataset', datasetId: 'dh9', stateKey: 'dh9' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: { dh9: new Set(['r_1', 'z']) },
      jupyterReadFilter: { dh9: ['r_2', 'z'] },
      clusterAssignments: {},
    }, {}, { dh9: ['dh9'] });
    expect(ddsH9.readScopes.dh9.read_ids).toBeUndefined();
    expect(ddsH9.readScopes.dh9.filter_groups).toEqual([['r_1', 'z'], ['r_2', 'z']]);
    const mH9 = compileScopeMatcher({ read_ids: ['z'], filter_groups: [['r_1', 'z'], ['r_2', 'z']] });
    expect(mH9('z')).toBe(true);
    expect(mH9('r')).toBe(false);
    useBrowserStore.setState({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh9', label: 'dh9', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'ph9', contentType: 'dataset', datasetId: 'dh9', stateKey: 'dh9' } as never],
      filteredReadIds: { dh9: new Set(['r_1', 'z']) },
      jupyterReadFilter: { dh9: ['r_2', 'z'] },
      clusterAssignments: {},
      clusterFocus: {},
      selectedClusters: {},
    } as never);
    const vtH9 = variantScanTarget(useBrowserStore.getState(), 'dh9', 'ph9');
    expect(vtH9.readIds).toBeUndefined();
    expect(vtH9.filterGroups).toEqual([['r_1', 'z'], ['r_2', 'z']]);

    // M4: executeRegionWindows rejects delayed /api/cluster-regions when jupyterReadFilter changes mid-flight
    const { executeRegionWindows } = await import('../utils/equivalentClustering');
    const stM4 = {
      ...useBrowserStore.getState(),
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm4', label: 'dm4', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'pm4', contentType: 'dataset', datasetId: 'dm4', stateKey: 'dm4' } as never],
      jupyterReadFilter: {},
      filteredReadIds: {},
      clusterAssignments: {},
      selectedClusters: {},
      clusterFocus: {},
      peaksByRule: { acc: [] },
      activeClusterTreeNodeId: null,
    };
    useBrowserStore.setState(stM4 as never);
    vi.stubGlobal('fetch', vi.fn(async () => {
      // Mutate jupyterReadFilter while /api/cluster-regions is in flight!
      useBrowserStore.setState({ jupyterReadFilter: { dm4: ['z'] } } as never);
      return new Response(JSON.stringify({
        results: { dm4: { assignments: { r: 0 } } },
        matched: { lengths: [200], balanced_fit_reads: 1, balanced: true, fit_reads: 1 },
        window_separation_nmi: null, reference_separation_nmi: null,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const basisM4 = {
      kind: 'ordered' as const,
      regions: [{ start: 50_100, end: 50_300, mode: 'accessibility', match: { groupId: 'g1', length: 200, memberSpecific: false } }],
    } as never;
    const winM4 = [{
      panel: stM4.panels[0], stateKey: 'dm4', result_key: 'dm4', dataset_id: 'dm4',
      chrom: 'chrS', start: 50_000, end: 56_000, genome: null, region_label: 'r1', blocks: [],
    }] as never;
    await expect(executeRegionWindows(stM4 as never, basisM4, winM4, () => {})).rejects.toThrow(/changed while clustering/);

    // M5: unionScope preserves exact numeric child restored by another panel over excluded parent
    const uM5 = unionScope([{ exclude_read_ids: ['r'] }, { read_ids: ['r_1'], exact_read_ids: true }]);
    expect(uM5.union_scopes?.length).toBe(2);
    const mM5 = compileScopeMatcher(uM5);
    expect(mM5('r_1')).toBe(true);
    expect(mM5('r')).toBe(false);
    expect(mM5('r_2')).toBe(false);
    expect(mM5('other')).toBe(true);

    // M8: delayed openMetaLocus startup superseded by resample does not overwrite newer view
    const { useMetaLocusStore, openMetaLocus, resample } = await import('../features/metaLocus/metaLocusStore');
    useMetaLocusStore.setState({
      status: { pool_id: 'pool-existing', status: 'ready' } as never,
      view: { generation: 20, seed: 1, count: 100, shown: 100, extra_count: 0 } as never,
      seed: 1, busy: false, error: null,
    });
    let releaseStartPool!: () => void;
    const startPoolGate = new Promise<void>(resolve => { releaseStartPool = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/view')) {
        return new Response(JSON.stringify({ generation: 21, seed: 9, count: 100, shown: 100, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (String(url).includes('/meta-locus') || String(url).includes('/meta_locus')) {
        await startPoolGate;
        return new Response(JSON.stringify({ pool_id: 'pool-delayed', status: 'ready', spec: { bed_path: '/tmp/a.bed' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    const pendingOpen = openMetaLocus({ bed_path: '/tmp/a.bed', flank: 500 } as never, { navigate: false });
    await new Promise(r => setTimeout(r, 10));
    await resample(9);
    expect(useMetaLocusStore.getState().view?.generation).toBe(21);
    releaseStartPool();
    await pendingOpen;
    expect(useMetaLocusStore.getState().view?.generation).toBe(21);
    expect(useMetaLocusStore.getState().status?.pool_id).toBe('pool-existing');

    // M9: Mixed group [[A, "wanted"]] accepts directly named qualified A without needing aliases
    const mM9 = compileScopeMatcher({ filter_groups: [[qA, 'wanted']] });
    expect(mM9(qA)).toBe(true);
    expect(mM9(qB)).toBe(false);

    // M10: Mixed qualified cluster selection intersects with active exact focus parent FIRST
    const cwM10 = clusterWindows({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm10', label: 'dm10', color: '#4c78a8', data_type: 'bam' } as never],
      panels: [{ id: 'pm10', contentType: 'dataset', datasetId: 'dm10', stateKey: 'dm10' } as never],
      selectedDatasets: new Set(),
      filteredReadIds: {},
      jupyterReadFilter: {},
      clusterAssignments: { dm10: { [qA]: 0, r_1: 1, [qB]: 1 } },
      clusterFocus: { dm10: new Set([0]) },
      selectedClusters: { dm10: new Set([1]) },
    } as never, ['dm10']);
    // Focus is cluster 0 ({qA}); selecting cluster 1 ({r_1, qB}) must intersect with exact focus {qA} -> []!
    expect(cwM10[0].read_ids).toEqual([]);
    expect(cwM10[0].exact_read_ids).toBe(true);
  });

  it('Round 38 H4, H11, M8, M9, M10, M11: empty jupyterReadFilter, per-cluster regularitySeries scope, group-only variants store isolation, meta-locus session reset invalidation, unionScope alias restoration, and ordinary/graph-primary displayedScope parity', async () => {
    const { panelDisplayScope, unionScope, compileScopeMatcher } = await import('../utils/panelDisplayScope');
    const { displayedScope } = await import('../utils/progressiveAnalysis');
    const { regularitySeries } = await import('../features/nucleosomes/RegularityView');
    const { useVariantsStore, scanFor } = await import('../features/variants/variantsState');
    const { useMetaLocusStore, openMetaLocus, restoreMetaLocusSession } = await import('../features/metaLocus/metaLocusStore');

    // H4: active empty jupyterReadFilter [] restricts to 0 reads (distinct from absent/undefined)
    const scEmptyJup = panelDisplayScope({
      panels: [{ id: 'p4', contentType: 'dataset', datasetId: 'd4', stateKey: 'd4' } as never],
      chrom: 'chrS', start: 50_000, end: 56_000,
      filteredReadIds: {},
      jupyterReadFilter: { d4: [] },
      clusterAssignments: {},
    }, {}, 'd4');
    expect(scEmptyJup.read_ids).toEqual([]);

    // H11: regularitySeries drops parent readScope when splitting into per-cluster series
    const regSeries = regularitySeries(
      [{
        obsId: 'o1', label: 'o1', color: '#000', datasetId: 'd11', panelId: 'p11', stateKey: 'd11',
        kind: 'linear', chrom: 'chrS', start: 50_000, end: 56_000,
        readIds: ['r', 'z'],
        readScope: { read_ids: ['r', 'z'], exact_read_ids: true },
      }],
      { d11: { r: 0, z: 1 } },
    );
    expect(regSeries.map(s => ({ ids: s.readIds, scope: s.readScope }))).toEqual([
      { ids: ['r'], scope: { read_ids: ['r'], exact_read_ids: true } },
      { ids: ['z'], scope: { read_ids: ['z'], exact_read_ids: true } },
    ]);

    // M8: group-only SNP scan with panelKey does NOT overwrite dataset-wide latest or leak to panel B
    useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
    const baseScan = {
      dataset_id: 'dm8', region: { chrom: 'chrS', start: 50_000, end: 56_000 },
      params: { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const },
      mode: 'basecall' as const, chemistry: 'test', reference: 'none' as const,
      n_reads: 4, median_depth: 4, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
    };
    useVariantsStore.getState().putScan({ ...baseScan, scan_key: 'sk-all', target: { datasetId: 'dm8', chrom: 'chrS', start: 50_000, end: 56_000 } });
    useVariantsStore.getState().putScan({
      ...baseScan, scan_key: 'sk-panelA', n_reads: 1,
      target: { datasetId: 'dm8', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r_1'], ['r_2']], panelKey: 'panelA' },
    });
    expect(scanFor('dm8', useVariantsStore.getState(), undefined, 'panelA')?.scan_key).toBe('sk-panelA');
    expect(scanFor('dm8', useVariantsStore.getState(), undefined, 'panelB')?.scan_key).toBe('sk-all');
    expect(useVariantsStore.getState().latest['dm8']).toBe('sk-all');

    // M9: restoreMetaLocusSession(null, false) invalidates in-flight openMetaLocus startup
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000 } as never);
    useMetaLocusStore.setState({ status: null, view: null, busy: false, error: null });
    let releaseOldOpen!: () => void;
    const oldOpenGate = new Promise<void>(resolve => { releaseOldOpen = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/view')) {
        return new Response(JSON.stringify({ generation: 11, seed: 1, count: 100, shown: 100, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      await oldOpenGate;
      return new Response(JSON.stringify({ pool_id: 'old', status: 'ready', chrom: 'meta:old', width: 1000, spec: { bed_path: '/tmp/old.bed' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const pendingOldOpen = openMetaLocus({ bed_path: '/tmp/old.bed', flank: 500 } as never);
    await new Promise(r => setTimeout(r, 10));
    await restoreMetaLocusSession(null, false);
    expect(useMetaLocusStore.getState().status).toBeNull();
    releaseOldOpen();
    await pendingOldOpen;
    expect(useMetaLocusStore.getState().status).toBeNull();
    expect(useMetaLocusStore.getState().view).toBeNull();
    expect(useBrowserStore.getState().chrom).toBe('chr1');

    // M10: unionScope preserves alias restoration for [{exclude:['r']},{read_ids:['r_1_2']}] and qualified alias
    const uM10Num = unionScope([{ exclude_read_ids: ['r'] }, { read_ids: ['r_1_2'] }]);
    expect(uM10Num.union_scopes?.length).toBe(2);
    const mM10Num = compileScopeMatcher(uM10Num);
    expect(mM10Num('r_1')).toBe(true);
    expect(mM10Num('r')).toBe(false);
    expect(mM10Num('r_2')).toBe(false);
    const qR = 'alignment-record:v1:lib1:r';
    const uM10Qual = unionScope([
      { exclude_read_ids: ['r'], alias_keys: { [qR]: [qR, 'r'] } },
      { read_ids: [qR], exact_read_ids: true, alias_keys: { [qR]: [qR, 'r'] } },
    ]);
    expect(uM10Qual.union_scopes?.length).toBe(2);
    expect(compileScopeMatcher(uM10Qual)(qR)).toBe(true);

    // M11: displayedScope rejects sibling chain1 in ordinary mode AND accepts linear placements for exact graph-primary
    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const gp = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    const ak = { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] };
    expect(displayedScope([c0, c1], [c0], ak, false)).toEqual([c0]);
    expect(displayedScope([c0, c1], [gp], ak, true)).toEqual([c0, c1]);
    expect(displayedScope([c0, c1], [gp], ak, false)).toEqual([c0, c1]);
  });

  it('Round 39 frontend regressions (H5, H12, M4, M7, M8, M9, M10)', async () => {
    const { regularitySeries } = await import('../features/nucleosomes/RegularityView');
    const { scanUnsharedRegions } = await import('../utils/equivalentScanning');
    const { useVariantsStore, scanFor } = await import('../features/variants/variantsState');
    const { variantScanTarget } = await import('../features/variants/scanTarget');
    const { useMetaLocusStore, restoreMetaLocusSession } = await import('../features/metaLocus/metaLocusStore');
    const { panelDisplayScope, unionScope, compileScopeMatcher } = await import('../utils/panelDisplayScope');
    const { displayedScope } = await import('../utils/progressiveAnalysis');

    // H5: active empty jupyterReadFilter ({ d: [] }) yields empty scope (hides all reads)
    const emptyNbScope = panelDisplayScope(
      {
        panels: [{ id: 'p5', contentType: 'dataset', datasetId: 'd5', stateKey: 'd5' }],
        jupyterReadFilter: { d5: [] },
        filteredReadIds: {},
        clusterAssignments: {},
        clusterFocus: {},
      } as never,
      'd5',
      'd5',
    );
    expect(emptyNbScope.read_ids).toEqual([]);
    expect(compileScopeMatcher(emptyNbScope)('r1')).toBe(false);

    // H12: regularitySeries preserves exact parent readScope (excludes numeric sibling r_1) and emits exact cluster readScope
    const r39Series = regularitySeries(
      [{
        obsId: 'o39', label: 'o39', color: '#000', datasetId: 'd39', panelId: 'p39', stateKey: 'd39',
        kind: 'linear', chrom: 'chrS', start: 50_000, end: 56_000,
        readIds: ['r'],
        readScope: { read_ids: ['r'], exact_read_ids: true },
      }],
      { d39: { r: 0, r_1: 0, z: 1 } },
    );
    expect(r39Series).toHaveLength(1);
    expect(r39Series[0].readIds).toEqual(['r']);
    expect(r39Series[0].readScope).toEqual({ read_ids: ['r'], exact_read_ids: true });

    // M4: scanUnsharedRegions forwards panel lift_hap to /api/scan_peaks
    const peakBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).includes('/api/scan_peaks')) {
        peakBodies.push(JSON.parse(String(init?.body ?? '{}')));
        return new Response(JSON.stringify({ peaks: [], layer_info: [], n_reads: 0 }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const m4State = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'd_hap', name: 'd_hap', data_type: 'bam' }],
      panels: [{ id: 'p_hap', contentType: 'dataset', datasetId: 'd_hap', stateKey: 'd_hap:hap1', liftHap: 'hap1' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: {}, jupyterReadFilter: {}, clusterAssignments: {}, clusterFocus: {},
      analysisSampleSeed: 'seed1',
    } as unknown as BrowserState;
    await scanUnsharedRegions(
      m4State,
      { minPeakWidth: 50, minReads: 5, smoothWidth: 100, thresholds: [0.5, 0.3, 0.15, 0.08] } as never,
      'accessibility',
      { peaks: [], summaries: [], panelIds: new Set(['p_hap']), remainder: p => [p] },
    );
    expect(peakBodies).toHaveLength(1);
    expect(peakBodies[0].lift_hap).toBe('hap1');

    // M7: clearing a panel filter and storing an unrestricted scan supersedes that panel's stale
    // restricted entry without wiping another split panel's independent restricted scan
    useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
    const mkScan = (scan_key: string, n_reads: number, target: Record<string, unknown>) => ({
      scan_key, dataset_id: 'dm7', n_reads, target,
      region: { chrom: 'chrS', start: 50_000, end: 56_000 },
      params: { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const },
      mode: 'basecall' as const, chemistry: 'test', reference: 'none' as const,
      median_depth: n_reads, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
    });
    useVariantsStore.getState().putScan(mkScan('sk-A-filt', 1, {
      datasetId: 'dm7', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'panelA',
    }) as never);
    useVariantsStore.getState().putScan(mkScan('sk-B-split', 2, {
      datasetId: 'dm7', chrom: 'chrS', start: 50_000, end: 56_000, readIds: ['r1', 'r2'], panelKey: 'panelB',
    }) as never);
    expect(scanFor('dm7', useVariantsStore.getState(), undefined, 'panelA')?.scan_key).toBe('sk-A-filt');
    // Unrestricted scan from panelA clears panelA's stale restricted latest entry while preserving panelB
    const unrestrictedTarget = variantScanTarget({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm7', name: 'dm7', data_type: 'bam' }],
      panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'dm7', stateKey: 'panelA' }],
      selectedPanelId: 'pA', selectedDatasets: new Set(),
      filteredReadIds: {}, jupyterReadFilter: {}, clusterAssignments: {}, clusterFocus: {},
    } as unknown as BrowserState, 'dm7', 'pA');
    expect(unrestrictedTarget.panelKey).toBeUndefined();
    useVariantsStore.getState().putScan(mkScan('sk-A-all', 4, unrestrictedTarget as unknown as Record<string, unknown>) as never, 'panelA');
    expect(scanFor('dm7', useVariantsStore.getState(), undefined, 'panelA')?.scan_key).toBe('sk-A-all');
    expect(scanFor('dm7', useVariantsStore.getState(), undefined, 'panelB')?.scan_key).toBe('sk-B-split');

    // M8: delayed restoreMetaLocusSession aborted by subsequent reset does not overwrite lastRealLocus
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000 } as never);
    useMetaLocusStore.setState({ status: null, view: null, busy: false, error: null, lastRealLocus: null });
    let releaseRestore!: () => void;
    const restoreGate = new Promise<void>(resolve => { releaseRestore = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/view')) {
        return new Response(JSON.stringify({ generation: 1, seed: 1, count: 50, shown: 50, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      await restoreGate;
      return new Response(JSON.stringify({ pool_id: 'delayed', status: 'ready', chrom: 'meta:delayed', width: 1000, spec: { bed_path: '/tmp/delayed.bed' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const pendingRestore = restoreMetaLocusSession({
      bed_path: '/tmp/delayed.bed', anchor: 'centre', flank_bp: 500, seed: 1, count: 50,
      extra_entries: [], lastRealLocus: { chrom: 'chrOLD', start: 10, end: 20 },
    }, false);
    await new Promise(r => setTimeout(r, 10));
    await restoreMetaLocusSession(null, false);
    expect(useMetaLocusStore.getState().lastRealLocus).toBeNull();
    releaseRestore();
    await pendingRestore;
    expect(useMetaLocusStore.getState().lastRealLocus).toBeNull();
    expect(useMetaLocusStore.getState().status).toBeNull();

    // M9: unionScope preserves exclusion-only suffix conflicts and nested union_scopes restoration
    const uExcl = unionScope([{ exclude_read_ids: ['r'] }, { exclude_read_ids: ['r_1'] }]);
    expect(uExcl.union_scopes?.length).toBe(2);
    const mExcl = compileScopeMatcher(uExcl);
    expect(mExcl('r_1_2')).toBe(true);
    expect(mExcl('r_1')).toBe(false);
    expect(mExcl('r')).toBe(true);

    const uNested = unionScope([{ exclude_read_ids: ['r'] }, { union_scopes: [{ read_ids: ['r_1_2'] }] }]);
    expect(uNested.union_scopes?.length).toBe(2);
    expect(compileScopeMatcher(uNested)('r_1')).toBe(true);

    // M10: graph-primary focus + linear chain0 filter intersects to [chain0], never widening to [chain0, chain1]
    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const gp = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    const ak = { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] };
    const m10Scope = panelDisplayScope(
      {
        panels: [{ id: 'p10', contentType: 'dataset', datasetId: 'd10', stateKey: 'd10' }],
        filteredReadIds: { d10: [c0] },
        jupyterReadFilter: {},
        clusterAssignments: { d10: { [gp]: 0 } },
        clusterFocus: { d10: new Set([0]) },
        activeReadKeys: { d10: ak },
      } as never,
      'd10',
      'd10',
    );
    expect(m10Scope.read_ids).toEqual([c0]);
    expect(displayedScope([c0, c1], m10Scope.read_ids, ak, Boolean(m10Scope.exact_read_ids))).toEqual([c0]);
  });

  it('Round 40 frontend regressions (H8, M4, M5, M6, M7, M8)', async () => {
    const { regularitySeries } = await import('../features/nucleosomes/RegularityView');
    const { clusterWindows, windowReadIds } = await import('../utils/clusterTargets');
    const { footprintSource } = await import('../utils/footprintSource');
    const { nucObservations } = await import('../features/nucleosomes/planner');
    const { unionScope } = await import('../utils/panelDisplayScope');
    const { useVariantsStore, scanFor } = await import('../features/variants/variantsState');
    const { useMetaLocusStore, openMetaLocus, cancelMetaLocus } = await import('../features/metaLocus/metaLocusStore');

    // H8: per-cluster regularitySeries with qualified exact readScope + ordinary filter_groups splits into
    // per-cluster series preserving parent filter_groups instead of falling back to pooled output
    const qA = 'alignment-record:v1:lib1:r';
    const qB = 'alignment-record:v1:lib2:s';
    const h8Series = regularitySeries(
      [{
        obsId: 'o40', label: 'o40', color: '#000', datasetId: 'd40', panelId: 'p40', stateKey: 'd40',
        kind: 'linear', chrom: 'chrS', start: 50_000, end: 56_000,
        readScope: { read_ids: [qA, qB], exact_read_ids: true, filter_groups: [['r', 's']] },
      }],
      { d40: { [qA]: 0, [qB]: 1 } },
    );
    expect(h8Series).toHaveLength(2);
    expect(h8Series[0].cluster).toBe(0);
    expect(h8Series[0].readScope).toEqual({ read_ids: [qA], exact_read_ids: true, filter_groups: [['r', 's']] });
    expect(h8Series[1].cluster).toBe(1);
    expect(h8Series[1].readScope).toEqual({ read_ids: [qB], exact_read_ids: true, filter_groups: [['r', 's']] });

    // M4: clusterWindows preserves specific linear placement chain0 when selecting graph-primary cluster 0
    // (both with focus active and without focus)
    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const gp = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    const ak = { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] };
    const mkM4State = (focused: boolean) => ({
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm4', label: 'dm4', color: '#000', data_type: 'bam' }],
      panels: [{ id: 'pm4', contentType: 'dataset', datasetId: 'dm4', stateKey: 'dm4' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dm4: new Set([c0]) },
      jupyterReadFilter: {},
      clusterAssignments: { dm4: { [gp]: 0 } },
      clusterFocus: focused ? { dm4: new Set([0]) } : {},
      selectedClusters: { dm4: new Set([0]) },
      activeReadKeys: { dm4: ak },
    } as never);
    expect(clusterWindows(mkM4State(true), ['dm4'])[0].read_ids).toEqual([c0]);
    expect(clusterWindows(mkM4State(false), ['dm4'])[0].read_ids).toEqual([c0]);

    // M5: windowReadIds retains opaque qualified B alongside A for mixed [[A, 's']], and
    // footprintSource / nucObservations omit approximate flat readIds when structured readScope is present
    expect(windowReadIds({
      read_ids: [qA, qB],
      exact_read_ids: true,
      filter_groups: [[qA, 's']],
    })).toEqual([qA, qB]);
    const stM5 = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dm5', label: 'dm5', color: '#000', data_type: 'bam' }],
      panels: [{ id: 'pm5', contentType: 'dataset', datasetId: 'dm5', stateKey: 'dm5' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dm5: new Set([qA, 's']) },
      jupyterReadFilter: {},
      clusterAssignments: { dm5: { [qA]: 0, [qB]: 0 } },
      clusterFocus: { dm5: new Set([0]) },
      selectedClusters: {},
      selectedFootprints: [],
    } as never;
    const fpM5 = footprintSource(stM5, { sourceIndex: -1, sourceDatasetId: 'dm5', referenceChrom: 'chrS', referenceAbsStart: 50_100, referenceAbsEnd: 50_300 } as never, ['dm5']);
    expect(fpM5.readScopesByDataset?.dm5?.read_ids).toEqual([qA, qB]);
    expect(fpM5.readIdsByDataset).toBeUndefined();
    const nucM5 = nucObservations(stM5);
    expect(nucM5[0].readScope?.read_ids).toEqual([qA, qB]);
    expect(nucM5[0].readIds).toBeUndefined();

    // M6: exclusion-only union of ordinary 'r' and qualified A (without alias_keys) preserves union_scopes
    const uM6 = unionScope([{ exclude_read_ids: ['r'] }, { exclude_read_ids: [qA] }]);
    expect(uM6.union_scopes).toEqual([{ exclude_read_ids: ['r'] }, { exclude_read_ids: [qA] }]);

    // M7: revisiting panel A's cached scan rebinds target/clientKey and does NOT restore panel B's cleared entry
    useVariantsStore.setState({ scans: {}, latest: {}, scanning: {}, hovered: null });
    const sharedSrvScan = {
      scan_key: 'srv-shared', dataset_id: 'dm7b', n_reads: 1,
      region: { chrom: 'chrS', start: 50_000, end: 56_000 },
      params: { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const },
      mode: 'basecall' as const, chemistry: 'test', reference: 'none' as const,
      median_depth: 1, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
    };
    const tgtA = { datasetId: 'dm7b', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'panelA' };
    const tgtB = { datasetId: 'dm7b', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'panelB' };
    useVariantsStore.getState().putScan({ ...sharedSrvScan, target: tgtA, clientKey: 'ck-A' } as never, 'panelA');
    useVariantsStore.getState().putScan({ ...sharedSrvScan, target: tgtB, clientKey: 'ck-B' } as never, 'panelB');
    useVariantsStore.getState().putScan({ ...sharedSrvScan, scan_key: 'srv-all', n_reads: 4, target: { datasetId: 'dm7b', chrom: 'chrS', start: 50_000, end: 56_000 } } as never, 'panelB');
    expect(scanFor('dm7b', useVariantsStore.getState(), undefined, 'panelB')?.scan_key).toBe('srv-all');
    // Rebinding panel A's cache hit must store under panelA, leaving panelB on srv-all
    const reboundA = { ...useVariantsStore.getState().scans['srv-shared'], target: tgtA, clientKey: 'ck-A' };
    useVariantsStore.getState().putScan(reboundA as never, 'panelA');
    expect(scanFor('dm7b', useVariantsStore.getState(), undefined, 'panelA')?.scan_key).toBe('srv-shared');
    expect(scanFor('dm7b', useVariantsStore.getState(), undefined, 'panelB')?.scan_key).toBe('srv-all');

    // M8: cancelling a building meta-locus invalidates delayed provisional initialView response
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000 } as never);
    useMetaLocusStore.setState({ status: null, view: null, busy: false, error: null, lastRealLocus: null });
    let releaseProvView!: () => void;
    const provViewGate = new Promise<void>(resolve => { releaseProvView = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.includes('/cancel')) {
        return new Response(JSON.stringify({ pool_id: 'p-cancel', status: 'cancelled', chrom: 'meta:p-cancel', width: 1000 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/view')) {
        await provViewGate;
        return new Response(JSON.stringify({ generation: 99, seed: 1, count: 50, shown: 50, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (init?.method === 'POST') {
        return new Response(JSON.stringify({
          pool_id: 'p-cancel', status: 'building', chrom: 'meta:p-cancel', width: 1000,
          progress: { fraction: 0.5 }, spec: { bed_path: '/tmp/c.bed' },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({
        pool_id: 'p-cancel', status: 'building', chrom: 'meta:p-cancel', width: 1000,
        progress: { fraction: 0.5 }, spec: { bed_path: '/tmp/c.bed' },
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const openP = openMetaLocus({ bed_path: '/tmp/c.bed', anchor: 'centre', flank_bp: 500 } as never);
    await new Promise(r => setTimeout(r, 20));
    await cancelMetaLocus();
    expect(useMetaLocusStore.getState().status?.status).toBe('cancelled');
    expect(useMetaLocusStore.getState().view).toBeNull();
    releaseProvView();
    await openP;
    expect(useMetaLocusStore.getState().status?.status).toBe('cancelled');
    expect(useMetaLocusStore.getState().view).toBeNull();
  });

  it('Round 41 regressions: H7 qualified insert_seq, H11 directional placement intersection, H12 single ordinary nuc scope, M5 lifted exclusion union, M6 async cancel busy, L1 per-panel SNP metadata', async () => {
    const { fetchInsertedSequence } = await import('../utils/svInsertedSequence');
    const { panelDisplayScope, unionScope } = await import('../utils/panelDisplayScope');
    const { clusterWindows } = await import('../utils/clusterTargets');
    const { nucObservations } = await import('../features/nucleosomes/planner');
    const { regularitySeries } = await import('../features/nucleosomes/RegularityView');
    const { useMetaLocusStore, openMetaLocus, cancelMetaLocus } = await import('../features/metaLocus/metaLocusStore');
    const { useVariantsStore, scanFor } = await import('../features/variants/variantsState');

    // H7: fetchInsertedSequence carries analysis_id and caches per qualified identity
    const qA = 'alignment-record:v1:lib1:r';
    const qB = 'alignment-record:v1:lib2:r';
    const seenUrls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const u = String(url);
      seenUrls.push(u);
      const seq = u.includes(encodeURIComponent(qA)) ? 'CCCC' : 'TTTT';
      return new Response(JSON.stringify({ seq }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));
    const sA = await fetchInsertedSequence({ datasetId: 'ml41', chrom: 'chrS', readId: 'r', analysisId: qA, event: { ref: 150, q: 150, len: 4 } });
    const sB = await fetchInsertedSequence({ datasetId: 'ml41', chrom: 'chrS', readId: 'r', analysisId: qB, event: { ref: 150, q: 150, len: 4 } });
    expect(sA).toBe('CCCC');
    expect(sB).toBe('TTTT');
    expect(seenUrls).toHaveLength(2);
    expect(seenUrls[0]).toContain(`analysis_id=${encodeURIComponent(qA)}`);
    expect(seenUrls[1]).toContain(`analysis_id=${encodeURIComponent(qB)}`);

    // H11: disjoint linear placements {chain0} ∩ {chain1} ∩ {gp} NEVER survive via graph-primary
    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const gp = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    const ak = { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] };
    const stH11 = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh11', label: 'dh11', color: '#000', data_type: 'bam' }],
      panels: [{ id: 'ph11', contentType: 'dataset', datasetId: 'dh11', stateKey: 'dh11' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dh11: new Set([c0]) },
      jupyterReadFilter: { dh11: [c1] },
      clusterAssignments: { dh11: { [gp]: 0 } },
      clusterFocus: { dh11: new Set([0]) },
      selectedClusters: { dh11: new Set([0]) },
      activeReadKeys: { dh11: ak },
      hiddenReadIds: {},
    } as never;
    expect(panelDisplayScope(stH11, 'dh11', 'dh11').read_ids).toEqual([]);
    expect(clusterWindows(stH11, ['dh11'])[0].read_ids).toEqual([]);
    // Non-disjoint {chain0} ∩ {gp} still preserves [chain0]
    const stH11Ok = { ...stH11, jupyterReadFilter: {} } as never;
    expect(panelDisplayScope(stH11Ok, 'dh11', 'dh11').read_ids).toEqual([c0]);
    expect(clusterWindows(stH11Ok, ['dh11'])[0].read_ids).toEqual([c0]);

    // H12: single ordinary panel filter travels as structured readScope.filter_groups so qualified
    // per-cluster regularitySeries splits instead of pooling into 1 observation
    const stH12 = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh12', label: 'dh12', color: '#000', data_type: 'bam' }],
      panels: [{ id: 'ph12', contentType: 'dataset', datasetId: 'dh12', stateKey: 'dh12' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dh12: new Set(['r', 's']) },
      jupyterReadFilter: {},
      clusterAssignments: { dh12: { [qA]: 0, [qB]: 1 } },
      clusterFocus: {},
      selectedClusters: {},
    } as never;
    const obsH12 = nucObservations(stH12);
    expect(obsH12[0].readIds).toEqual(['r', 's']);
    expect(obsH12[0].readScope).toEqual({ filter_groups: [['r', 's']] });
    const serH12 = regularitySeries(obsH12, { dh12: { [qA]: 0, [qB]: 1 } });
    expect(serH12).toHaveLength(2);
    expect(serH12[0].cluster).toBe(0);
    expect(serH12[0].readScope).toEqual({ read_ids: [qA], exact_read_ids: true, filter_groups: [['r', 's']] });
    expect(serH12[1].cluster).toBe(1);
    expect(serH12[1].readScope).toEqual({ read_ids: [qB], exact_read_ids: true, filter_groups: [['r', 's']] });
    // Verify wire serializer omits redundant flat readIds when structured readScope is present
    const { geometryRequestBody } = await import('../features/nucleosomes/api');
    const wireH12 = geometryRequestBody(obsH12, { cohort: 'overlapping' });
    expect(wireH12.observations[0].readScope).toEqual({ filter_groups: [['r', 's']] });
    expect((wireH12.observations[0] as Record<string, unknown>).readIds).toBeUndefined();

    // M5: exclusion-only union of chain0 and graph-primary preserves union_scopes (does not widen to {})
    const uM5 = unionScope([{ exclude_read_ids: [c0] }, { exclude_read_ids: [gp] }]);
    expect(uM5.union_scopes).toEqual([{ exclude_read_ids: [c0] }, { exclude_read_ids: [gp] }]);

    // M6: async cancel returning building -> polled cancelled clears busy=false
    vi.useFakeTimers();
    try {
      useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000 } as never);
      useMetaLocusStore.setState({ status: null, view: null, busy: false, error: null, lastRealLocus: null });
      let cancelCalled = false;
      vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.includes('/cancel')) {
          cancelCalled = true;
          return new Response(JSON.stringify({ pool_id: 'p-async-cancel', status: 'building', chrom: 'meta:p-async-cancel', width: 1000 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (u.includes('/view')) {
          return new Response(JSON.stringify({ generation: 1, seed: 1, count: 50, shown: 50, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (init?.method === 'POST') {
          return new Response(JSON.stringify({
            pool_id: 'p-async-cancel', status: 'building', chrom: 'meta:p-async-cancel', width: 1000,
            progress: { fraction: 0.1 }, spec: { bed_path: '/tmp/c2.bed' },
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          pool_id: 'p-async-cancel', status: cancelCalled ? 'cancelled' : 'building', chrom: 'meta:p-async-cancel', width: 1000,
          progress: { fraction: 0.1 }, spec: { bed_path: '/tmp/c2.bed' },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }));
      const openPromise = openMetaLocus({ bed_path: '/tmp/c2.bed', anchor: 'centre', flank_bp: 500 } as never);
      await vi.advanceTimersByTimeAsync(10);
      await cancelMetaLocus();
      await vi.advanceTimersByTimeAsync(500);
      await openPromise;
      expect(useMetaLocusStore.getState().status?.status).toBe('cancelled');
      expect(useMetaLocusStore.getState().busy).toBe(false);
    } finally {
      vi.useRealTimers();
    }

    // L1: simultaneously active panels sharing one server scan_key preserve independent target & clientKey
    useVariantsStore.setState({ scans: {}, latest: {}, panelMeta: {}, scanning: {}, hovered: null });
    const sharedL1 = {
      scan_key: 'srv-l1-shared', dataset_id: 'dl1', n_reads: 2,
      region: { chrom: 'chrS', start: 50_000, end: 56_000 },
      params: { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const },
      mode: 'basecall' as const, chemistry: 'test', reference: 'none' as const,
      median_depth: 2, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
    };
    const tgtL1A = { datasetId: 'dl1', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'panelA' };
    const tgtL1B = { datasetId: 'dl1', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'panelB' };
    useVariantsStore.getState().putScan({ ...sharedL1, target: tgtL1A, clientKey: 'ck-L1-A' } as never, 'panelA');
    useVariantsStore.getState().putScan({ ...sharedL1, target: tgtL1B, clientKey: 'ck-L1-B' } as never, 'panelB');
    useVariantsStore.getState().putScan({ ...sharedL1, target: tgtL1A, clientKey: 'ck-L1-A' } as never, 'panelA');
    const gotA = scanFor('dl1', useVariantsStore.getState(), undefined, 'panelA');
    const gotB = scanFor('dl1', useVariantsStore.getState(), undefined, 'panelB');
    expect(gotA?.target?.panelKey).toBe('panelA');
    expect(gotA?.clientKey).toBe('ck-L1-A');
    expect(gotB?.target?.panelKey).toBe('panelB');
    expect(gotB?.clientKey).toBe('ck-L1-B');
  });

  it('Round 42 regressions: H9 broad lift-record disjoint intersection, M2 per-cluster placement preservation, M6 local graph-primary exclusion union, M7 superseded poll guard, L1 selector panelMeta', async () => {
    const { panelDisplayScope, unionScope, assignmentsInScope } = await import('../utils/panelDisplayScope');
    const { clusterWindows } = await import('../utils/clusterTargets');
    const { regularitySeries } = await import('../features/nucleosomes/RegularityView');
    const { useMetaLocusStore, openMetaLocus, resample } = await import('../features/metaLocus/metaLocusStore');
    const { useVariantsStore, scanFor } = await import('../features/variants/variantsState');

    const c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]';
    const c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]';
    const gp = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]';
    const rk = 'lift-record:v1 ["d","plus","recA:0"]';
    const ak = { [c0]: [c0, rk, 'plus'], [c1]: [c1, rk, 'plus'] };

    // H9: focused broad lift-record:v1 + disjoint [c0] and [c1] produces empty scope in both panelDisplayScope & clusterWindows
    const stH9 = {
      chrom: 'chrS', start: 50_000, end: 56_000,
      datasets: [{ id: 'dh9', label: 'dh9', color: '#000', data_type: 'bam' }],
      panels: [{ id: 'ph9', contentType: 'dataset', datasetId: 'dh9', stateKey: 'dh9' }],
      selectedDatasets: new Set<string>(),
      filteredReadIds: { dh9: new Set([c0]) },
      jupyterReadFilter: { dh9: [c1] },
      clusterAssignments: { dh9: { [rk]: 0 } },
      clusterFocus: { dh9: new Set([0]) },
      selectedClusters: { dh9: new Set([0]) },
      activeReadKeys: { dh9: ak },
      hiddenReadIds: {},
    } as never;
    expect(panelDisplayScope(stH9, {}, 'dh9').read_ids).toEqual([]);
    expect(clusterWindows(stH9, ['dh9'])[0].read_ids).toEqual([]);
    // Non-disjoint [c0] ∩ [rk] still keeps [c0]
    const stH9Ok = { ...stH9, jupyterReadFilter: {} } as never;
    expect(panelDisplayScope(stH9Ok, {}, 'dh9').read_ids).toEqual([c0]);
    expect(clusterWindows(stH9Ok, ['dh9'])[0].read_ids).toEqual([c0]);

    // M2: per-cluster regularitySeries preserves narrower parent exact linear placement [c0] conjunctively
    const m2Series = regularitySeries(
      [{
        obsId: 'om2', label: 'om2', color: '#000', datasetId: 'dm2', panelId: 'pm2', stateKey: 'dm2',
        kind: 'linear', chrom: 'chrS', start: 50_000, end: 56_000,
        readScope: { read_ids: [c0], exact_read_ids: true },
      }],
      { dm2: { [rk]: 0 } },
    );
    expect(m2Series).toHaveLength(1);
    expect(m2Series[0].readScope).toEqual({
      read_ids: [rk],
      exact_read_ids: true,
      filter_groups: [[c0]],
    });

    // M6: preserved exclusion union of [c0] and [gp] excludes c0 and includes c1 locally (matching backend)
    const uM6 = unionScope([{ exclude_read_ids: [c0] }, { exclude_read_ids: [gp] }]);
    expect(uM6.union_scopes).toHaveLength(2);
    const filteredM6 = assignmentsInScope({ [c0]: 0, [c1]: 1 }, uM6);
    expect(filteredM6).toEqual({ [c1]: 1 });

    // M7: stale terminal poll (success or error) superseded by a newer resample() neither clears busy nor navigates away
    vi.useFakeTimers();
    try {
      useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000 } as never);
      useMetaLocusStore.setState({ status: null, view: null, busy: false, error: null, lastRealLocus: null, dialogOpen: false });
      let rejectStaleView!: (err: Error) => void;
      let resolveResample!: (res: Response) => void;
      let viewCallCount = 0;
      vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.includes('/view')) {
          viewCallCount += 1;
          if (viewCallCount === 1) {
            return await new Promise<Response>((_res, rej) => { rejectStaleView = rej; });
          }
          return await new Promise<Response>(res => { resolveResample = res; });
        }
        if (init?.method === 'POST') {
          return new Response(JSON.stringify({
            pool_id: 'p-m7', status: 'building', chrom: 'meta:p-m7', width: 1000,
            progress: { fraction: 0.1 }, spec: { bed_path: '/tmp/m7.bed' },
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({
          pool_id: 'p-m7', status: 'ready', chrom: 'meta:p-m7', width: 1000,
          progress: { fraction: 1 }, spec: { bed_path: '/tmp/m7.bed' },
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }));
      const openP = openMetaLocus({ bed_path: '/tmp/m7.bed', anchor: 'centre', flank_bp: 500 } as never);
      await vi.advanceTimersByTimeAsync(10);
      // Poll returned ready and is now awaiting stale initialView #1; start a newer resample(42)
      const resP = resample(42);
      await vi.advanceTimersByTimeAsync(10);
      expect(useMetaLocusStore.getState().busy).toBe(true);
      // Resolve newer resample(42) cleanly -> on meta:p-m7 with seed 42
      resolveResample(new Response(JSON.stringify({ generation: 2, seed: 42, count: 50, shown: 50, extra_count: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      await resP;
      expect(useMetaLocusStore.getState().view?.seed).toBe(42);
      expect(useBrowserStore.getState().chrom).toBe('meta:p-m7');
      // Now fail stale initialView #1 from the superseded poll -> MUST NOT navigate back to chr1 or open dialog!
      rejectStaleView(new Error('stale view failed'));
      await openP;
      expect(useBrowserStore.getState().chrom).toBe('meta:p-m7');
      expect(useMetaLocusStore.getState().dialogOpen).toBe(false);
      expect(useMetaLocusStore.getState().error).toBeNull();
    } finally {
      vi.useRealTimers();
    }

    // L1: selector carrying { scans, latest, panelMeta } keeps A & B metadata independent
    useVariantsStore.setState({ scans: {}, latest: {}, panelMeta: {}, scanning: {}, hovered: null });
    const shared = {
      scan_key: 'srv-r42-l1', dataset_id: 'dl42', n_reads: 2,
      region: { chrom: 'chrS', start: 50_000, end: 56_000 },
      params: { min_maf: 0.1, min_depth: 5, both_strands: false, min_bq: 20, min_mapq: 0, max_indel: 10, mode: 'auto' as const },
      mode: 'basecall' as const, chemistry: 'test', reference: 'none' as const,
      median_depth: 2, fixed: 0, snps: [], hp: {}, elapsed_ms: 1,
    };
    const tA = { datasetId: 'dl42', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'pA' };
    const tB = { datasetId: 'dl42', chrom: 'chrS', start: 50_000, end: 56_000, filterGroups: [['r1']], panelKey: 'pB' };
    useVariantsStore.getState().putScan({ ...shared, target: tA, clientKey: 'ck-pA' } as never, 'pA');
    useVariantsStore.getState().putScan({ ...shared, target: tB, clientKey: 'ck-pB' } as never, 'pB');
    const s = useVariantsStore.getState();
    const sel = { scans: s.scans, latest: s.latest, panelMeta: s.panelMeta };
    expect(scanFor('dl42', sel, undefined, 'pA')?.target?.panelKey).toBe('pA');
    expect(scanFor('dl42', sel, undefined, 'pA')?.clientKey).toBe('ck-pA');
    expect(scanFor('dl42', sel, undefined, 'pB')?.target?.panelKey).toBe('pB');
    expect(scanFor('dl42', sel, undefined, 'pB')?.clientKey).toBe('ck-pB');
  });

  it('Round 43 regressions (H3, H8, H11, M3, M5, M7, M8)', async () => {
    const { fetchInsertedSequence, clearInsertedSequenceCache } = await import('../utils/svInsertedSequence');
    const { panelDisplayScope } = await import('../utils/panelDisplayScope');
    const { supportingReadIds } = await import('../components/tracks/read-track/svDrawing');
    const { requestSvSplit, splitBySv } = await import('../utils/svAlleleSplit');
    const { variantScanTarget } = await import('../features/variants/scanTarget');
    const { nucObservations } = await import('../features/nucleosomes/planner');
    const { useReadActionsStore } = await import('../stores/readActionsStore');
    const { restoreMetaLocusFromUrl, openMetaLocus, useMetaLocusStore } = await import('../features/metaLocus/metaLocusStore');
    const metaApi = await import('../features/metaLocus/api');

    // H3: insertion sequence cache invalidates when dataset source_identity changes
    clearInsertedSequenceCache();
    let seqCalls = 0;
    const prevFetch = globalThis.fetch;
    try {
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/sv/insert_seq')) {
          seqCalls += 1;
          return new Response(JSON.stringify({ seq: seqCalls === 1 ? 'A'.repeat(70) : 'T'.repeat(70) }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }) as typeof fetch;
      useBrowserStore.setState({
        datasets: [{ id: 'd_h3', name: 'd_h3', data_type: 'bam', path: '/a.bam', source_identity: 'rev1' } as never],
      });
      const s1 = await fetchInsertedSequence({ datasetId: 'd_h3', chrom: 'chr1', readId: 'r', event: { ref: 250, q: 150, len: 70 } });
      expect(s1).toBe('A'.repeat(70));
      useBrowserStore.setState({
        datasets: [{ id: 'd_h3', name: 'd_h3', data_type: 'bam', path: '/a.bam', source_identity: 'rev2' } as never],
      });
      const s2 = await fetchInsertedSequence({ datasetId: 'd_h3', chrom: 'chr1', readId: 'r', event: { ref: 250, q: 150, len: 70 } });
      expect(s2).toBe('T'.repeat(70));
      expect(seqCalls).toBe(2);

      // H8 + M8: requestSvSplit forwards structured scope; splitBySv retries on showQcFailReads flip and records computed policy
      const splitBodies: Array<Record<string, unknown>> = [];
      let resolveFirstSplit!: (r: Response) => void;
      let splitAttempt = 0;
      globalThis.fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes('/api/sv/split')) {
          const parsed = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
          splitBodies.push(parsed);
          splitAttempt += 1;
          if (splitAttempt === 1) {
            return new Promise<Response>(res => { resolveFirstSplit = res; });
          }
          return Promise.resolve(new Response(JSON.stringify({
            assignments: { r_ok: 1 }, counts: [0, 1, 0], label: 'DEL 70 bp', margin: 20,
          }), { status: 200 }));
        }
        return Promise.resolve(new Response(JSON.stringify({}), { status: 200 }));
      }) as typeof fetch;
      useBrowserStore.setState({ showDuplicateReads: false, showQcFailReads: true, svSplits: {}, clusterAssignments: {} });
      const pSplit = splitBySv({
        stateKey: 'd_m8', datasetId: 'd_m8', chrom: 'chr1', viewStart: 0, viewEnd: 800,
        readIds: ['alignment-record:v1:del1'], exactReadIds: true, excludeReadIds: ['r_bad'],
      }, { t: 'D', ref: 250, len: 70 });
      await Promise.resolve();
      // Flip QC-fail off while first request is in flight!
      useBrowserStore.setState({ showQcFailReads: false });
      resolveFirstSplit(new Response(JSON.stringify({
        assignments: { r_qc: 0 }, counts: [1, 0, 0], label: 'DEL 70 bp', margin: 20,
      }), { status: 200 }));
      const finalDef = await pSplit;
      expect(splitBodies.length).toBe(2);
      expect(splitBodies[0].read_ids).toEqual(['alignment-record:v1:del1']);
      expect(splitBodies[0].exact_read_ids).toBe(true);
      expect(splitBodies[0].exclude_read_ids).toEqual(['r_bad']);
      expect(splitBodies[0].include_qcfail).toBe(true);
      expect(splitBodies[1].include_qcfail).toBe(false);
      expect(finalDef.includeQcFail).toBe(false);
      expect(finalDef.counts).toEqual([0, 1, 0]);
      void requestSvSplit;
    } finally {
      globalThis.fetch = prevFetch;
    }

    // H11: Menu-hidden reads propagate into variantScanTarget AND nucObservations
    const prevExcl = useReadActionsStore.getState().excludedReadIds;
    try {
      useReadActionsStore.setState({ excludedReadIds: {} });
      useReadActionsStore.getState().excludeReads('d_h11', ['r_hidden']);
      const stH11 = {
        ...useBrowserStore.getState(),
        chrom: 'chr1', start: 0, end: 1000,
        datasets: [{ id: 'd_h11', name: 'd_h11', data_type: 'bam', path: '/h11.bam' } as never],
        panels: [{ id: 'p_h11', contentType: 'dataset' as const, datasetId: 'd_h11', stateKey: 'd_h11' } as never],
        selectedDatasets: new Set<string>(),
        filteredReadIds: {}, clusterFocus: {}, selectedClusters: {}, clusterAssignments: {},
      };
      const vTarget = variantScanTarget(stH11 as never, 'd_h11');
      expect(vTarget.excludeReadIds).toEqual(['r_hidden']);
      const nObs = nucObservations(stH11 as never);
      expect(nObs[0]?.readScope?.exclude_read_ids).toEqual(['r_hidden']);
    } finally {
      useReadActionsStore.setState({ excludedReadIds: prevExcl });
    }

    // M3: Broad alternative {rk, chain0} or {qname, chain0} retains rk (so chain1 stays eligible),
    // while disjoint {chain0} ∩ {chain1} ∩ {rk} still yields []
    const rkM3 = 'lift-record:v1 ["mol:v1:L|r","r","sha0:0"]';
    const ch0M3 = 'lift-cohort:v1 ["mol:v1:L|r","r","sha0:0",0,"chain0"]';
    const ch1M3 = 'lift-cohort:v1 ["mol:v1:L|r","r","sha0:0",1,"chain1"]';
    const baseM3 = {
      chrom: 'chr1', start: 0, end: 1000,
      panels: [{ id: 'pm3', contentType: 'dataset' as const, datasetId: 'dm3', stateKey: 'dm3' } as never],
      datasets: [{ id: 'dm3', name: 'dm3', data_type: 'bam_livelift' } as never],
      selectedDatasets: new Set<string>(),
      clusterAssignments: { dm3: { [rkM3]: 1 } },
      clusterFocus: { dm3: new Set([1]) },
      selectedClusters: {},
      jupyterReadFilter: {},
    };
    const scBroadRk = panelDisplayScope({ ...baseM3, filteredReadIds: { dm3: new Set([rkM3, ch0M3]) } } as never, {}, 'dm3');
    expect(scBroadRk.read_ids).toContain(rkM3);
    const scBroadQn = panelDisplayScope({ ...baseM3, filteredReadIds: { dm3: new Set(['r', ch0M3]) } } as never, {}, 'dm3');
    expect(scBroadQn.read_ids).toContain(rkM3);
    const scDisj = panelDisplayScope({
      ...baseM3,
      filteredReadIds: { dm3: new Set([ch0M3]) },
      jupyterReadFilter: { dm3: [ch1M3] },
    } as never, {}, 'dm3');
    expect(scDisj.read_ids).toEqual([]);

    // M5: supportingReadIds preserves qualified row identities for shared QNAME
    const clDel = { id: 'D:250:70', t: 'D' as const, ref: 250, len: 70, end: 320, support: 1, informative: 2, sa_support: 0 };
    const supIds = supportingReadIds([
      { id: 'r', analysis_id: 'alignment-record:v1:carrier', reference_start: 100, reference_end: 600, sv: [{ t: 'D', ref: 250, len: 70, q: 150 }] } as never,
      { id: 'r', analysis_id: 'alignment-record:v1:ref', reference_start: 100, reference_end: 600, sv: [] } as never,
    ], clDel, 'chr1', 'confirmed');
    expect(supIds).toEqual(['alignment-record:v1:carrier']);

    // M7: Superseded URL restore of pool A never navigates pool B, and ongoing 'building' pool is not cleared as failed
    let resolvePoolA!: (st: never) => void;
    const startSpy = vi.spyOn(metaApi, 'startMetaLocusPool').mockImplementation((spec) => {
      if (spec.bed_path === '/a.bed') {
        return new Promise(res => { resolvePoolA = res as never; });
      }
      if (spec.bed_path === '/building.bed') {
        return Promise.resolve({
          pool_id: 'pBuild', status: 'building', flank_bp: 250, spec: { bed_path: '/building.bed', regions_sha256: 'shaB' },
        } as never);
      }
      return Promise.resolve({
        pool_id: 'pB', status: 'ready', flank_bp: 250, spec: { bed_path: '/b.bed', regions_sha256: 'shaB' },
      } as never);
    });
    const statusSpy = vi.spyOn(metaApi, 'metaLocusStatus').mockResolvedValue({
      pool_id: 'pBuild', status: 'building', flank_bp: 250, progress: { fraction: 0.1 },
      spec: { bed_path: '/building.bed', regions_sha256: 'shaB' },
    } as never);
    const viewSpy = vi.spyOn(metaApi, 'setMetaLocusView').mockResolvedValue({
      pool_id: 'pB', seed: 1, count: 10, total: 10, shown: 10, extra: 0,
    } as never);
    vi.useFakeTimers();
    try {
      const pRestoreA = restoreMetaLocusFromUrl(
        { spec: { bed_path: '/a.bed', anchor: 'center', flank_bp: 250 }, seed: 1, count: 10, sha: 'shaA', back: { chrom: 'chr1', start: 0, end: 1000 } },
        { start: 90, end: 105 },
      );
      await openMetaLocus({ bed_path: '/b.bed', anchor: 'center', flank_bp: 250 }, { seed: 1, count: 10 });
      expect(useBrowserStore.getState().chrom).toBe('meta:pB');
      const bStart = useBrowserStore.getState().start;
      const bEnd = useBrowserStore.getState().end;
      resolvePoolA({ pool_id: 'pA', status: 'ready', flank_bp: 250, spec: { bed_path: '/a.bed', regions_sha256: 'shaA' } } as never);
      const okA = await pRestoreA;
      expect(okA).toBe(false);
      expect(useBrowserStore.getState().chrom).toBe('meta:pB');
      expect([useBrowserStore.getState().start, useBrowserStore.getState().end]).toEqual([bStart, bEnd]);

      // Ongoing building pool stays building and enters meta contig instead of clearing status as failed
      const okBuild = await restoreMetaLocusFromUrl(
        { spec: { bed_path: '/building.bed', anchor: 'center', flank_bp: 250 }, seed: 1, count: 10, sha: 'shaB', back: { chrom: 'chr1', start: 0, end: 1000 } },
        { start: 50, end: 150 },
      );
      expect(okBuild).toBe(true);
      expect(useMetaLocusStore.getState().status?.pool_id).toBe('pBuild');
      expect(useBrowserStore.getState().chrom).toBe('meta:pBuild');
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
      startSpy.mockRestore();
      statusSpy.mockRestore();
      viewSpy.mockRestore();
    }
  });

  it('Round 44 polish: H8 DAF strand in Variants, H9 menu-hidden reads in Footprints/Co-acc, M6 clearing root filter unlocks displayed_only_v1', async () => {
    const { variantScanTarget, svScanTarget } = await import('../features/variants/scanTarget');
    const { clientScanKey } = await import('../features/variants/useSnpScan');
    const { DEFAULT_SNP_PARAMS } = await import('../features/variants/api');
    const { footprintSource } = await import('../utils/footprintSource');
    const { buildCoaccMatrixRequestKey } = await import('../utils/coaccRequestKey');
    const { useReadActionsStore } = await import('../stores/readActionsStore');

    const prevExcl = useReadActionsStore.getState().excludedReadIds;
    try {
      // H8: DAF strand propagates into variantScanTarget, svScanTarget, and clientScanKey
      useBrowserStore.setState({
        chrom: 'chr2L',
        start: 1000,
        end: 2000,
        datasets: [{ id: 'daf1', label: 'daf1', data_type: 'bam', path: '/daf1.bam', color: '#000' } as never],
        panels: [{ id: 'p_ct', contentType: 'dataset', datasetId: 'daf1', stateKey: 'daf1', strand: 'CT' } as never],
        selectedDatasets: new Set(['daf1']),
        activePanelId: 'p_ct',
      });
      const ctTarget = variantScanTarget(useBrowserStore.getState(), 'daf1');
      expect(ctTarget.strand).toBe('CT');
      expect(svScanTarget(useBrowserStore.getState(), 'daf1').strand).toBe('CT');
      const ctKey = clientScanKey(ctTarget, DEFAULT_SNP_PARAMS, false, 'id');
      const unstrandedKey = clientScanKey({ ...ctTarget, strand: undefined }, DEFAULT_SNP_PARAMS, false, 'id');
      expect(ctKey).not.toBe(unstrandedKey);

      // H9: Menu-hidden reads propagate into footprintSource.readScopesByDataset and Coacc request key
      useReadActionsStore.setState({ excludedReadIds: { daf1: new Set(['hide_me']) } });
      const fpSrc = footprintSource(
        useBrowserStore.getState(),
        { sourceIndex: -1, sourceDatasetId: 'daf1', referenceChrom: 'chr2L', referenceAbsStart: 1200, referenceAbsEnd: 1300 } as never,
        ['daf1'],
      );
      expect(fpSrc.readScopesByDataset?.daf1?.exclude_read_ids).toEqual(['hide_me']);

      const coaccBase = buildCoaccMatrixRequestKey({
        chrom: 'chr2L', start: 1000, end: 2000, datasetIds: ['daf1'],
        normalization: 'oe', scaling: 'linear', colormap: 'fall', minCoverage: 20, binSize: 50,
        signalType: 'accessibility', sampleSeed: 's', maxSize: 400, genes: [], refreshKey: 0,
      });
      const coaccHidden = buildCoaccMatrixRequestKey({
        chrom: 'chr2L', start: 1000, end: 2000, datasetIds: ['daf1'],
        normalization: 'oe', scaling: 'linear', colormap: 'fall', minCoverage: 20, binSize: 50,
        readScopesByDataset: { daf1: { exclude_read_ids: ['hide_me'] } },
        signalType: 'accessibility', sampleSeed: 's', maxSize: 400, genes: [], refreshKey: 0,
      });
      expect(coaccHidden).not.toBe(coaccBase);

      // M6: Clearing root read filter unlocks displayed_only_v1 when fit was filtered (or legacy unknown),
      // while preserving displayed_only_v1 when fit was explicitly unfiltered (filtered_at_fit: false).
      useBrowserStore.setState({
        filteredReadIds: { daf1: new Set(['r1', 'r2']) },
        clusterPreparationSamples: {
          daf1: {
            dataset_id: 'daf1', result_key: 'daf1', method: 'displayed_only_v1',
            chrom: 'chr2L', start: 1000, end: 2000, sample_seed: 's',
            target_names: 2, selected_names: 2, total_alignments: 2, prepared_reads: 2, used: 2,
            fingerprint: 'display:1:daf1', fitted_read_ids: ['r1', 'r2'], filtered_at_fit: true,
          },
        },
      });
      useBrowserStore.getState().setFilteredReadIds('daf1', null);
      expect(useBrowserStore.getState().clusterPreparationSamples.daf1).toBeUndefined();

      useBrowserStore.setState({
        filteredReadIds: { daf1: new Set(['r1']) },
        clusterPreparationSamples: {
          daf1: {
            dataset_id: 'daf1', result_key: 'daf1', method: 'displayed_only_v1',
            chrom: 'chr2L', start: 1000, end: 2000, sample_seed: 's',
            target_names: 50, selected_names: 50, total_alignments: 50, prepared_reads: 50, used: 50,
            fingerprint: 'display:2:daf1', fitted_read_ids: ['r1', 'r2'], filtered_at_fit: false,
          },
        },
      });
      useBrowserStore.getState().setFilteredReadIds('daf1', null);
      expect(useBrowserStore.getState().clusterPreparationSamples.daf1?.method).toBe('displayed_only_v1');
    } finally {
      useReadActionsStore.setState({ excludedReadIds: prevExcl });
    }
  });
});
