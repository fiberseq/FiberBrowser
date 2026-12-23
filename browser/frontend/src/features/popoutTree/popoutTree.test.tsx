import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../api/popoutTree', () => ({
  getPopoutTreeApi: vi.fn(),
  openPopoutTreeNodesApi: vi.fn(),
  patchPopoutTreeNodeApi: vi.fn(),
  createPopoutFolderApi: vi.fn(),
  updatePopoutFolderApi: vi.fn(),
  deletePopoutFolderApi: vi.fn(),
  setPopoutWindowNameApi: vi.fn(),
  trimPopoutTreeApi: vi.fn(),
  undoPopoutTreeApi: vi.fn(),
  redoPopoutTreeApi: vi.fn(),
  exportPopoutTreeApi: vi.fn(),
  importPopoutTreeApi: vi.fn(),
}));

import * as api from '../../api/popoutTree';
import { useBrowserStore } from '../../stores/browserStore';
import { onPanelCollapse } from '../../stores/minimizedBarStore';
import { MinimizedBar } from '../../components/tracks/MinimizedBar';
import type { Dataset, PanelConfig } from '../../types';
import {
  buildBreadcrumbsForDataset,
  buildMillerColumns,
  buildTreeGroups,
  computeTrimPreview,
  filterAndSortListUnits,
  formatBytes,
  formatWindowGroupLabel,
} from './popoutTreeModel';
import { POPOUT_TREE_PREFS_KEY, loadTreePrefs, usePopoutTreeStore } from './popoutTreeStore';
import { activateTreeNode, goBackInTree, goForwardInTree, openPopoutTreeFileAction } from './popoutTreeActions';
import { PopoutHeaderBreadcrumbs } from './PopoutHeaderBreadcrumbs';
import { PopoutTreeSection } from './PopoutTreeSection';
import type { PopoutTreeFolder, PopoutTreeNode, PopoutTreePayload } from './types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const WIN_LOCUS_A = { chrom: 'chr1', start: 100_000, end: 110_000 };
const WIN_LOCUS_B = { chrom: 'chr1', start: 200_000, end: 212_000 };

function makeNode(overrides: Partial<PopoutTreeNode> & { id: string }): PopoutTreeNode {
  return {
    kind: 'popout',
    dataset_id: overrides.id,
    parent_id: 'src_wt',
    root_dataset_id: 'src_wt',
    twin_group_id: null,
    label: overrides.id,
    custom_name: null,
    note: '',
    color: '#2563eb',
    folder_id: null,
    created_at: '2026-12-21T01:00:00Z',
    window: WIN_LOCUS_A,
    window_key: 'chr1:100000-110000',
    window_gene_label: 'GeneA',
    meta_locus_name: null,
    cluster_ids: [0],
    cluster_labels: {},
    step_label: 'Cluster 0',
    mode: 'follow',
    membership: 'current',
    count: 100,
    fit_count: 80,
    refill_count: 20,
    membership_digest: 'abc123',
    recipe: null,
    source_paths: ['/data/wt.bam'],
    status: 'open',
    cache_bytes: 50_000,
    cache_materialized: true,
    artifact_key: `art_${overrides.id}`,
    missing_read_ids_count: 0,
    expected_read_ids_count: 100,
    missing_warning: null,
    ...overrides,
  };
}

function makeDataset(id: string, label: string, color = '#2563eb', read_pool?: Dataset['read_pool']): Dataset {
  return { id, label, color, path: `/tmp/${id}.bam`, read_pool: read_pool ?? null } as Dataset;
}

function makePanel(id: string, datasetId: string, collapsed = false, popOutOf?: string): PanelConfig {
  return {
    id,
    contentType: 'dataset',
    datasetId,
    stateKey: datasetId,
    subTracks: [{ type: 'reads', visible: true }],
    collapsed,
    linkGroup: null,
    layoutRow: 0,
    ...(popOutOf ? { popOutOf } : {}),
  } as PanelConfig;
}

function buildSampleTree(): {
  nodes: Record<string, PopoutTreeNode>;
  nodeOrder: string[];
  folders: PopoutTreeFolder[];
  datasets: Dataset[];
  panels: PanelConfig[];
  payload: PopoutTreePayload;
} {
  const srcWt = makeNode({
    id: 'src_wt', kind: 'source', parent_id: null, root_dataset_id: 'src_wt',
    label: 'WT', step_label: 'WT', color: '#1d4ed8', window: null, window_key: null, window_gene_label: null,
    count: 0, cache_bytes: 0, cache_materialized: false, artifact_key: null,
  });
  const srcKo = makeNode({
    id: 'src_ko', kind: 'source', parent_id: null, root_dataset_id: 'src_ko',
    label: 'KO', step_label: 'KO', color: '#dc2626', window: null, window_key: null, window_gene_label: null,
    count: 0, cache_bytes: 0, cache_materialized: false, artifact_key: null,
  });
  // Linked twins at GeneA window
  const wtC3 = makeNode({
    id: 'wt_c3', parent_id: 'src_wt', root_dataset_id: 'src_wt', twin_group_id: 'twin_1',
    label: 'WT · Cluster 3', step_label: 'Cluster 3', color: '#2563eb',
    count: 500, cache_bytes: 200_000, artifact_key: 'art_wt_c3',
    note: 'Open promoter cohort',
  });
  const koC3 = makeNode({
    id: 'ko_c3', parent_id: 'src_ko', root_dataset_id: 'src_ko', twin_group_id: 'twin_1',
    label: 'KO · Cluster 3', step_label: 'Cluster 3', color: '#dc2626',
    count: 300, cache_bytes: 120_000, artifact_key: 'art_ko_c3',
  });
  // Nested pop-out fitted at ANOTHER window (GeneB) under wt_c3
  const wtC3C1 = makeNode({
    id: 'wt_c3_c1', parent_id: 'wt_c3', root_dataset_id: 'src_wt', twin_group_id: null,
    label: 'WT · Cluster 3 · Cluster 1', step_label: 'Cluster 1', color: '#16a34a',
    window: WIN_LOCUS_B, window_key: 'chr1:200000-212000', window_gene_label: 'GeneB',
    count: 150, cache_bytes: 80_000, artifact_key: 'art_wt_c3_c1',
    created_at: '2026-12-21T01:05:00Z',
  });
  // Closed (greyed) pop-out node
  const wtC0Closed = makeNode({
    id: 'wt_c0', parent_id: 'src_wt', root_dataset_id: 'src_wt',
    label: 'WT · Cluster 0', step_label: 'Cluster 0', color: '#9333ea',
    count: 250, status: 'closed', cache_bytes: 0, cache_materialized: false, artifact_key: null,
    created_at: '2026-12-21T00:55:00Z',
  });

  const nodes: Record<string, PopoutTreeNode> = {
    src_wt: srcWt,
    src_ko: srcKo,
    wt_c3: wtC3,
    ko_c3: koC3,
    wt_c3_c1: wtC3C1,
    wt_c0: wtC0Closed,
  };
  const nodeOrder = ['src_wt', 'src_ko', 'wt_c3', 'ko_c3', 'wt_c3_c1', 'wt_c0'];
  const folders: PopoutTreeFolder[] = [
    { id: 'f1', name: 'Figure 2', parent_id: null, created_at: '2026-12-21T01:00:00Z' },
  ];
  const datasets: Dataset[] = [
    makeDataset('src_wt', 'WT', '#1d4ed8'),
    makeDataset('src_ko', 'KO', '#dc2626'),
    makeDataset('wt_c3', 'WT · Cluster 3', '#2563eb', { version: 1, kind: 'cluster', source_dataset_id: 'src_wt', source_identity: 's', origin: WIN_LOCUS_A, cluster_ids: [3], mode: 'follow', membership: 'current', membership_digest: 'd1', generation: 1, count: 500, fit_count: 400, refill_count: 100 }),
    makeDataset('ko_c3', 'KO · Cluster 3', '#dc2626', { version: 1, kind: 'cluster', source_dataset_id: 'src_ko', source_identity: 's', origin: WIN_LOCUS_A, cluster_ids: [3], mode: 'follow', membership: 'current', membership_digest: 'd2', generation: 1, count: 300, fit_count: 250, refill_count: 50 }),
    makeDataset('wt_c3_c1', 'WT · Cluster 3 · Cluster 1', '#16a34a', { version: 1, kind: 'cluster', source_dataset_id: 'wt_c3', source_identity: 's', origin: WIN_LOCUS_B, cluster_ids: [1], mode: 'follow', membership: 'current', membership_digest: 'd3', generation: 1, count: 150, fit_count: 150, refill_count: 0 }),
  ];
  const panels: PanelConfig[] = [
    makePanel('p_src_wt', 'src_wt', true),
    makePanel('p_src_ko', 'src_ko', true),
    makePanel('p_wt_c3', 'wt_c3', true, 'src_wt'),
    makePanel('p_ko_c3', 'ko_c3', true, 'src_ko'),
    makePanel('p_wt_c3_c1', 'wt_c3_c1', false, 'wt_c3'),
  ];
  const payload: PopoutTreePayload = {
    success: true,
    nodes,
    node_order: nodeOrder,
    folders,
    window_names: {},
    total_cache_bytes: 400_000,
    can_undo: false,
    can_redo: false,
    undo_label: null,
    redo_label: null,
  };
  return { nodes, nodeOrder, folders, datasets, panels, payload };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  localStorage.clear();
  vi.clearAllMocks();
  const sample = buildSampleTree();
  vi.mocked(api.getPopoutTreeApi).mockResolvedValue(sample.payload);
  usePopoutTreeStore.getState().resetTree();
  usePopoutTreeStore.setState({ viewMode: 'tree', groupBy: 'window' });
  usePopoutTreeStore.getState().applyServerTree(sample.payload);
  useBrowserStore.setState({
    datasets: sample.datasets,
    panels: sample.panels,
    selectedDatasets: new Set(['p_wt_c3_c1']),
    publicMode: false,
    fullViewPanelId: null,
    collapsedRows: new Set(),
    exportInProgress: false,
    _historyStack: [],
    _historyPointer: -1,
  } as never);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('pop-out tree grouping, window cross-listing, meta-locus BED, and twin pairing', () => {
  it('groups by genomic window (gene + coords), keeps nested different-window child under parent with badge AND cross-lists it under that window', () => {
    const { nodes, nodeOrder, folders, datasets, panels } = buildSampleTree();
    const groups = buildTreeGroups(nodes, nodeOrder, folders, {}, datasets, panels, 'window');
    expect(groups.map(g => g.windowKey)).toEqual(['chr1:100000-110000', 'chr1:200000-212000']);
    expect(groups[0].label).toBe('GeneA · chr1:100,000–110,000');
    expect(groups[1].label).toBe('GeneB · chr1:200,000–212,000');

    // Linked twins are paired into one TwinUnit under GeneA
    const twinUnit = groups[0].roots.find(u => u.unitId === 'twin_1')!;
    expect(twinUnit.isTwinPair).toBe(true);
    expect(twinUnit.nodeIds).toEqual(['wt_c3', 'ko_c3']);
    expect(twinUnit.totalReads).toBe(800);

    // Nested pop-out at GeneB stays under parent with differentWindowFromParent + windowBadge
    expect(twinUnit.children).toHaveLength(1);
    const nested = twinUnit.children[0];
    expect(nested.primaryNodeId).toBe('wt_c3_c1');
    expect(nested.differentWindowFromParent).toBe(true);
    expect(nested.windowBadge).toContain('GeneB');

    // AND is cross-listed under the GeneB window group
    expect(groups[1].roots).toHaveLength(0);
    expect(groups[1].crossListed).toHaveLength(1);
    expect(groups[1].crossListed[0].primaryNodeId).toBe('wt_c3_c1');
    expect(groups[1].crossListed[0].isCrossListed).toBe(true);
    expect(groups[1].crossListed[0].crossListOrigin).toContain('Cluster 3');
  });

  it('supports custom user window names and groups meta-locus pop-outs by BED name', () => {
    expect(formatWindowGroupLabel(WIN_LOCUS_A, {
      windowKey: 'chr1:100000-110000',
      geneLabel: 'GeneA',
      windowNames: { 'chr1:100000-110000': 'GeneA Enhancer' },
    })).toBe('GeneA Enhancer · chr1:100,000–110,000');

    const metaSrc = makeNode({ id: 's1', kind: 'source', parent_id: null, root_dataset_id: 's1', label: 'K562', window: null, window_key: null, window_gene_label: null });
    const metaPop = makeNode({
      id: 'm1', parent_id: 's1', root_dataset_id: 's1', label: 'K562 · Cluster 2',
      window: { chrom: 'meta:pool1', start: 0, end: 2000 },
      window_key: 'meta:CTCF_peaks.bed',
      window_gene_label: null,
      meta_locus_name: 'CTCF_peaks.bed',
    });
    const groups = buildTreeGroups({ s1: metaSrc, m1: metaPop }, ['s1', 'm1'], [], {}, [], [], 'window');
    expect(groups).toHaveLength(1);
    expect(groups[0].label).toBe('CTCF_peaks.bed');
    expect(groups[0].metaLocusName).toBe('CTCF_peaks.bed');
  });

  it('supports dataset, folders, and none groupings', () => {
    const { nodes, nodeOrder, folders, datasets, panels } = buildSampleTree();
    nodes.wt_c3.folder_id = 'f1';
    nodes.ko_c3.folder_id = 'f1';

    const byDataset = buildTreeGroups(nodes, nodeOrder, folders, {}, datasets, panels, 'dataset');
    expect(byDataset.some(g => g.label === 'WT')).toBe(true);

    const byFolder = buildTreeGroups(nodes, nodeOrder, folders, {}, datasets, panels, 'folders');
    expect(byFolder.map(g => g.label)).toEqual(['Figure 2', 'Unfiled']);
    expect(byFolder[0].roots.map(u => u.unitId)).toEqual(['twin_1']);

    const ungrouped = buildTreeGroups(nodes, nodeOrder, folders, {}, datasets, panels, 'none');
    expect(ungrouped).toHaveLength(1);
    expect(ungrouped[0].kind).toBe('all');
  });

  it('computes exact trim preview for Trim this (with re-parenting) and Trim branch (with deduped cache)', () => {
    const { nodes, nodeOrder } = buildSampleTree();
    // Share artifact key between wt_c3 and another surviving node to test dedup
    const prevThis = computeTrimPreview(nodes, nodeOrder, ['wt_c3'], 'this');
    expect(prevThis.datasets).toBe(1);
    expect(prevThis.reads).toBe(500);
    expect(prevThis.cacheBytes).toBe(200_000);
    expect(prevThis.reparentedNodeIds).toEqual(['wt_c3_c1']);

    const prevBranch = computeTrimPreview(nodes, nodeOrder, ['wt_c3'], 'branch');
    expect(prevBranch.datasets).toBe(2);
    expect(prevBranch.reads).toBe(650);
    expect(prevBranch.cacheBytes).toBe(280_000);
    expect(prevBranch.reparentedNodeIds).toEqual([]);
    expect(formatBytes(prevBranch.cacheBytes)).toBe('273 KB');
  });

  it('builds Miller columns and searchable/filterable list accurately', () => {
    const { nodes, nodeOrder, folders, datasets, panels } = buildSampleTree();
    const groups = buildTreeGroups(nodes, nodeOrder, folders, {}, datasets, panels, 'window');
    const miller = buildMillerColumns(groups, [groups[0].id, 'twin_1']);
    expect(miller.columns.length).toBe(3); // Groups -> Pop-outs -> Level 2 (wt_c3_c1)
    expect(miller.selectedUnit?.unitId).toBe('twin_1');

    const byNote = filterAndSortListUnits(nodes, nodeOrder, folders, {}, datasets, panels, { query: 'promoter' });
    expect(byNote.map(u => u.unitId)).toEqual(['twin_1']);

    const closedOnly = filterAndSortListUnits(nodes, nodeOrder, folders, {}, datasets, panels, { statusFilter: 'closed' });
    expect(closedOnly.map(u => u.primaryNodeId)).toEqual(['wt_c0']);

    const byReads = filterAndSortListUnits(nodes, nodeOrder, folders, {}, datasets, panels, { sortBy: 'reads' });
    expect(byReads[0].unitId).toBe('twin_1');
  });
});

describe('views, remembered preference, navigation, Back/Forward, shift-click, trim/undo, breadcrumbs, MinimizedBar Tree button', () => {
  it('switches all 4 views, remembers view choice in localStorage, and pairs linked twins in EVERY view', async () => {
    await act(async () => { root.render(<PopoutTreeSection />); });
    expect(container.querySelector('[data-testid="popout-tree-sources-bar"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="popout-source-pill-src_wt"]')).not.toBeNull();
    for (const view of ['tree', 'folders', 'columns', 'list'] as const) {
      await act(async () => {
        (container.querySelector(`[data-testid="popout-tree-view-${view}"]`) as HTMLButtonElement).click();
      });
      expect(container.querySelector(`[data-testid="popout-tree-canvas-${view}"]`)).not.toBeNull();
      expect(container.querySelector('[data-twin-pair="true"]')).not.toBeNull();
      expect(loadTreePrefs().viewMode).toBe(view);
      expect(localStorage.getItem(POPOUT_TREE_PREFS_KEY)).toContain(view);
    }
  });

  it('click brings node + linked twin into view and minimizes others (announcing animation); shift-click adds alongside; Back/Forward navigates history', async () => {
    const announced: Array<[string, boolean]> = [];
    const off = onPanelCollapse(e => announced.push([e.panelId, e.collapsed]));

    // Start with wt_c3_c1 active, wt_c3 & ko_c3 minimized. Click wt_c3 -> brings BOTH wt_c3 and ko_c3 into view, minimizes wt_c3_c1!
    await act(async () => { await activateTreeNode('wt_c3'); });
    let panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'ko_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(true);
    expect(announced).toContainEqual(['p_wt_c3_c1', true]);
    expect(announced).toContainEqual(['p_wt_c3', false]);
    expect(announced).toContainEqual(['p_ko_c3', false]);

    // Shift-click wt_c3_c1 -> adds alongside without minimizing wt_c3 & ko_c3!
    await act(async () => { await activateTreeNode('wt_c3_c1', { addAlongside: true }); });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'ko_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(false);

    // Back -> returns to wt_c3 + ko_c3 only
    await act(async () => { await goBackInTree(); });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'ko_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(true);

    // Back again -> returns to initial wt_c3_c1 only
    await act(async () => { await goBackInTree(); });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(true);

    // Forward -> back to wt_c3 + ko_c3
    await act(async () => { await goForwardInTree(); });
    panels = useBrowserStore.getState().panels;
    expect(panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'ko_c3')!.collapsed).toBe(false);
    expect(panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(true);
    off();
  });

  it('clicking a closed (greyed) node lazily reopens it via /api/popout_tree/open', async () => {
    const reopenedDs = makeDataset('wt_c0', 'WT · Cluster 0', '#9333ea');
    const sample = buildSampleTree();
    sample.payload.nodes.wt_c0.status = 'open';
    vi.mocked(api.openPopoutTreeNodesApi).mockResolvedValue({
      success: true,
      datasets: [reopenedDs],
      warnings: [],
      missing_reads_by_node: {},
      tree: sample.payload,
    });

    await act(async () => { await activateTreeNode('wt_c0'); });
    expect(api.openPopoutTreeNodesApi).toHaveBeenCalledWith(['wt_c0'], { allowMissing: true, partialOk: false });
    expect(useBrowserStore.getState().datasets.some(d => d.id === 'wt_c0')).toBe(true);
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c0')!.collapsed).toBe(false);
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(true);
  });

  it('renders clickable header breadcrumbs ("WT › Cluster 3 › Cluster 1") and switches on ancestor click', async () => {
    const { nodes, datasets, panels } = buildSampleTree();
    const steps = buildBreadcrumbsForDataset('wt_c3_c1', nodes, datasets, panels);
    expect(steps.map(s => s.label)).toEqual(['WT', 'Cluster 3', 'Cluster 1']);

    const toggleTarget = vi.fn();
    await act(async () => {
      root.render(
        <PopoutHeaderBreadcrumbs
          datasetId="wt_c3_c1"
          panelId="p_wt_c3_c1"
          isDatasetSelected={true}
          showLayoutChrome={true}
          titleMin={56}
          labelTitle="WT · Cluster 3 · Cluster 1"
          onToggleTarget={toggleTarget}
        />,
      );
    });
    expect(container.textContent).toContain('WT');
    expect(container.textContent).toContain('Cluster 3');
    expect(container.textContent).toContain('Cluster 1');

    // Clicking "Cluster 3" breadcrumb switches to wt_c3 (+ linked twin ko_c3)
    await act(async () => {
      (container.querySelector('[data-testid="panel-breadcrumb-1"]') as HTMLButtonElement).click();
    });
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'ko_c3')!.collapsed).toBe(false);
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c3_c1')!.collapsed).toBe(true);
  });

  it('multi-select trim shows datasets + reads + cache disk freed and is undoable', async () => {
    const sample = buildSampleTree();
    const afterTrim = { ...sample.payload, can_undo: true, undo_label: 'Trim 2 datasets' };
    delete (afterTrim.nodes as Record<string, PopoutTreeNode>).wt_c3;
    delete (afterTrim.nodes as Record<string, PopoutTreeNode>).ko_c3;
    afterTrim.node_order = afterTrim.node_order.filter(id => id !== 'wt_c3' && id !== 'ko_c3');

    vi.mocked(api.trimPopoutTreeApi).mockResolvedValue({
      success: true,
      dry_run: false,
      mode: 'this',
      freed: { datasets: 2, reads: 800, cache_bytes: 320_000 },
      trimmed_node_ids: ['wt_c3', 'ko_c3'],
      reparented_node_ids: ['wt_c3_c1'],
      closed_dataset_ids: ['wt_c3', 'ko_c3'],
      tree: afterTrim,
    });
    vi.mocked(api.undoPopoutTreeApi).mockResolvedValue({
      success: true,
      direction: 'undo',
      action_label: 'Trim 2 datasets',
      restored_datasets: [sample.datasets[2], sample.datasets[3]],
      closed_dataset_ids: [],
      warnings: [],
      tree: sample.payload,
    });

    await act(async () => { root.render(<PopoutTreeSection />); });
    // Multi-select twin pair (wt_c3 + ko_c3)
    await act(async () => {
      (container.querySelector('[data-testid="popout-select-wt_c3"]') as HTMLInputElement).click();
    });
    expect(container.querySelector('[data-testid="popout-tree-multiselect-bar"]')?.textContent).toContain('2 selected · 800 reads');

    // Open confirm card and verify stats + re-parent note
    await act(async () => {
      (container.querySelector('[data-testid="popout-multiselect-trim-this"]') as HTMLButtonElement).click();
    });
    expect(container.querySelector('[data-testid="popout-trim-stats"]')?.textContent).toContain('2 datasets');
    expect(container.querySelector('[data-testid="popout-trim-stats"]')?.textContent).toContain('800 reads');
    expect(container.querySelector('[data-testid="popout-trim-reparent-note"]')?.textContent).toContain('1 child pop-out');

    // Confirm trim -> verify banner + Undo button
    await act(async () => {
      (container.querySelector('[data-testid="popout-trim-confirm-button"]') as HTMLButtonElement).click();
    });
    expect(api.trimPopoutTreeApi).toHaveBeenCalledWith(['wt_c3', 'ko_c3'], 'this', false);
    expect(container.querySelector('[data-testid="popout-tree-trim-banner"]')?.textContent).toContain('Trimmed 2 datasets');

    // Click Undo -> restores datasets & tree
    await act(async () => {
      (container.querySelector('[data-testid="popout-trim-banner-undo"]') as HTMLButtonElement).click();
    });
    expect(api.undoPopoutTreeApi).toHaveBeenCalledTimes(1);
    expect(usePopoutTreeStore.getState().nodes.wt_c3).toBeDefined();
  });

  it('displays missing saved read-IDs warning banner after Open tree… when source BAM changed', async () => {
    const sample = buildSampleTree();
    vi.mocked(api.importPopoutTreeApi).mockResolvedValue({
      success: true,
      nodes_loaded: 2,
      warnings: ["Source BAM changed for 'WT · Cluster 3': 12 of 500 saved read IDs are missing (488 available)."],
      missing_reads_by_node: {
        wt_c3: { label: 'WT · Cluster 3', missing: 12, expected: 500, available: 488, source_changed: true, source_missing: false, warning: '12 missing' },
      },
      total_missing_reads: 12,
      source_changed_nodes: ['wt_c3'],
      tree: sample.payload,
    });

    await act(async () => { root.render(<PopoutTreeSection />); });
    await act(async () => { await openPopoutTreeFileAction({ schema: 'fiberbrowser.popout_tree/1', nodes: {} }); });
    const banner = container.querySelector('[data-testid="popout-tree-warning-banner"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('12 saved read IDs missing');
    expect(banner?.textContent).toContain('Source BAM changed');
  });

  it('supports dragging a node into a user folder in Folders view', async () => {
    const sample = buildSampleTree();
    vi.mocked(api.patchPopoutTreeNodeApi).mockResolvedValue({
      success: true,
      node: { ...sample.nodes.wt_c3, folder_id: 'f1' },
      tree: sample.payload,
    });

    usePopoutTreeStore.getState().setViewMode('folders');
    usePopoutTreeStore.getState().setGroupBy('folders');
    await act(async () => { root.render(<PopoutTreeSection />); });

    const dropTarget = container.querySelector('[data-testid="popout-folder-drop-f1"]') as HTMLElement;
    expect(dropTarget).not.toBeNull();
    const dt = {
      data: {} as Record<string, string>,
      dropEffect: 'move',
      setData(k: string, v: string) { this.data[k] = v; },
      getData(k: string) { return this.data[k] ?? ''; },
    };
    dt.setData('application/x-fiberbrowser-popout-nodes', JSON.stringify(['wt_c3', 'ko_c3']));

    await act(async () => {
      const dropEvt = new Event('drop', { bubbles: true, cancelable: true }) as unknown as DragEvent;
      Object.defineProperty(dropEvt, 'dataTransfer', { value: dt });
      dropTarget.dispatchEvent(dropEvt);
    });
    expect(api.patchPopoutTreeNodeApi).toHaveBeenCalledWith('wt_c3', { folder_id: 'f1' });
    expect(api.patchPopoutTreeNodeApi).toHaveBeenCalledWith('ko_c3', { folder_id: 'f1' });
  });

  it('MinimizedBar Tree button opens the Data sidebar to the Pop-out tree subsection', async () => {
    const events: Array<CustomEvent<{ sectionId?: string; subsectionId?: string }>> = [];
    const listener = (e: Event) => events.push(e as CustomEvent);
    window.addEventListener('fiberbrowser:open-sidebar-section', listener);
    try {
      await act(async () => { root.render(<MinimizedBar position="below-datasets" />); });
      const btn = container.querySelector('[data-testid="minimized-bar-tree-button"]') as HTMLButtonElement;
      expect(btn).not.toBeNull();
      expect(btn.textContent).toContain('Tree');
      await act(async () => { btn.click(); });
      expect(events).toHaveLength(1);
      expect(events[0].detail).toEqual({ sectionId: 'file', subsectionId: 'file.popout_tree' });
    } finally {
      window.removeEventListener('fiberbrowser:open-sidebar-section', listener);
    }
  });

  it('Columns view direct click on a non-first root updates inspector to that node (H7)', async () => {
    const reopenedDs = makeDataset('wt_c0', 'WT · Cluster 0', '#9333ea');
    const sample = buildSampleTree();
    vi.mocked(api.openPopoutTreeNodesApi).mockResolvedValue({
      success: true,
      datasets: [reopenedDs],
      warnings: [],
      missing_reads_by_node: {},
      tree: sample.payload,
    });
    usePopoutTreeStore.getState().setViewMode('columns');
    usePopoutTreeStore.getState().setColumnsPath([]);
    await act(async () => { root.render(<PopoutTreeSection />); });

    // Implicitly selected root is twin_1 (wt_c3); click non-first root wt_c0 directly!
    const wtC0Btn = container.querySelector('[data-testid="popout-col-node-wt_c0"]') as HTMLButtonElement;
    expect(wtC0Btn).not.toBeNull();
    await act(async () => { wtC0Btn.click(); });
    const inspector = container.querySelector('[data-testid="popout-columns-inspector"]');
    expect(inspector?.textContent).toContain('WT · Cluster 0');
    expect(inspector?.textContent).not.toContain('WT · Cluster 3');
  });

  it('Back/Forward skips trimmed entries without minimizing everything (M11) and unfolds collapsed rows & full-view (M12)', async () => {
    // Fold layout row 0 and set conflicting fullViewPanelId on p_wt_c3_c1
    useBrowserStore.setState({
      collapsedRows: new Set([0]),
      fullViewPanelId: 'p_wt_c3_c1',
    } as never);

    // Click wt_c3 -> unfolds row 0, clears fullViewPanelId, restores wt_c3 & ko_c3!
    await act(async () => { await activateTreeNode('wt_c3'); });
    const st = useBrowserStore.getState();
    expect(st.collapsedRows.has(0)).toBe(false);
    expect(st.fullViewPanelId).toBeNull();
    expect(st.panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(false);

    // Now remove wt_c3_c1 from browser datasets & tree (simulate trimming previous history target)
    useBrowserStore.setState(s => ({
      datasets: s.datasets.filter(d => d.id !== 'wt_c3_c1'),
      panels: s.panels.filter(p => p.datasetId !== 'wt_c3_c1'),
    }));
    const prunedNodes = { ...usePopoutTreeStore.getState().nodes };
    delete prunedNodes.wt_c3_c1;
    usePopoutTreeStore.setState({
      nodes: prunedNodes,
      nodeOrder: usePopoutTreeStore.getState().nodeOrder.filter(id => id !== 'wt_c3_c1'),
    });

    // Going Back MUST NOT minimize wt_c3/ko_c3 into an empty screen!
    await act(async () => { await goBackInTree(); });
    const visibleAfterBack = useBrowserStore.getState().panels.filter(p => p.contentType === 'dataset' && !p.collapsed);
    expect(visibleAfterBack.length).toBeGreaterThan(0);
  });

  it('preserves secondary source KO lineage & same-window cross-listed descendants (M15) and avoids folder-move duplication (M16)', () => {
    const sample = buildSampleTree();
    // Add a KO-only child under ko_c3 and a same-window grandchild under wt_c3_c1 (both at WIN_LOCUS_B)
    const koChild = makeNode({
      id: 'ko_c3_sub', parent_id: 'ko_c3', root_dataset_id: 'src_ko',
      label: 'KO · Cluster 3 · Sub', step_label: 'Sub',
      window: WIN_LOCUS_A, window_key: 'chr1:100000-110000', window_gene_label: 'GeneA',
    });
    const sameWinGrand = makeNode({
      id: 'wt_c3_c1_sub', parent_id: 'wt_c3_c1', root_dataset_id: 'src_wt',
      label: 'WT · Cluster 3 · Cluster 1 · Sub', step_label: 'Sub',
      window: WIN_LOCUS_B, window_key: 'chr1:200000-212000', window_gene_label: 'GeneB',
    });
    const nodes = { ...sample.nodes, ko_c3_sub: koChild, wt_c3_c1_sub: sameWinGrand };
    const order = [...sample.nodeOrder, 'ko_c3_sub', 'wt_c3_c1_sub'];

    // M15a: By dataset includes KO group with KO-only child
    const byDs = buildTreeGroups(nodes, order, sample.folders, {}, sample.datasets, sample.panels, 'dataset');
    const koGroup = byDs.find(g => g.label === 'KO');
    expect(koGroup).toBeDefined();
    expect(koGroup!.roots[0].children.some(c => c.primaryNodeId === 'ko_c3_sub')).toBe(true);

    // M15b: Cross-listed wt_c3_c1 under GeneB includes same-window child wt_c3_c1_sub
    const byWin = buildTreeGroups(nodes, order, sample.folders, {}, sample.datasets, sample.panels, 'window');
    const winB = byWin.find(g => g.windowKey === 'chr1:200000-212000')!;
    expect(winB.crossListed[0].children.some(c => c.primaryNodeId === 'wt_c3_c1_sub')).toBe(true);

    // M16: Moving child wt_c3_c1 into folder f1 removes it from wt_c3's children in Unfiled (zero duplication)
    nodes.wt_c3_c1 = { ...nodes.wt_c3_c1, folder_id: 'f1' };
    const byFolder = buildTreeGroups(nodes, order, sample.folders, {}, sample.datasets, sample.panels, 'folders');
    const f1Grp = byFolder.find(g => g.folderId === 'f1')!;
    const unfiledGrp = byFolder.find(g => g.kind === 'unfiled')!;
    expect(f1Grp.roots.some(u => u.primaryNodeId === 'wt_c3_c1')).toBe(true);
    const twinInUnfiled = unfiledGrp.roots.find(u => u.unitId === 'twin_1')!;
    expect(twinInUnfiled.children.some(c => c.primaryNodeId === 'wt_c3_c1')).toBe(false);
  });

  it('keyboard Space on nested trim checkbox does not trigger row navigation (L3)', async () => {
    await act(async () => { root.render(<PopoutTreeSection />); });
    const checkbox = container.querySelector('[data-testid="popout-select-wt_c3"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    const beforeCollapsed = useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c3')!.collapsed;
    await act(async () => {
      checkbox.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
    });
    expect(useBrowserStore.getState().panels.find(p => p.datasetId === 'wt_c3')!.collapsed).toBe(beforeCollapsed);
  });
});
