// @vitest-environment jsdom
/**
 * Unit & integration tests for cluster pop-outs as datasets (3.2).
 *
 * Covers:
 * - Pure SHA-256 `membershipDigest` parity with Node crypto / Python hashlib.sha256.
 * - Linked vs unlinked source panel resolution (never pooling linked datasets).
 * - Display-scope membership filtering (hidden reads, readFilter, fit vs refill breakdown,
 *   sampled-without-refill notice, unsupported kinds: BigBed, bam_livelift, alt_allele, meta:, graph).
 * - Outside-fitted-region detection, window coverage checks, and naming deduplication.
 * - PopOutPicker defaults (Follow, Include refill, Minimize source), union vs separate, linked notice,
 *   unsupported dataset warning.
 * - PopoutAwayBanner ("Outside the fitted region · Go back") navigation.
 * - executeClusterPopout: panel insertion with `popOutOf`, minimizing source, targeting children only,
 *   single undo step with `createdDatasets`, and undo/redo `datasetChangesBetween`.
 * - followRefreshJobs: runs on zoom-out inside fitted region, skips Freeze / Paused / covered / outside.
 * - Read track cluster colour-bar context menu actions (`pop-out-cluster-now`, `pop-out-cluster-picker`).
 * - Plot Follow `targetKey` invalidation on `poolGen` change.
 */
import { createHash } from 'node:crypto';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { datasetChangesBetween } from '../../stores/historySlice';
import { buildReadMenu } from '../../components/tracks/read-track/readMenuModel';
import { targetKey } from '../plots/usePlotTargets';
import type { Dataset, PanelConfig, ReadPoolDescriptor } from '../../types';
import {
  buildPopoutDatasetName,
  canonicalMembers,
  captureFitModelSnapshot,
  membershipDigest,
  popoutOutsideFittedRegion,
  popoutUnsupportedReason,
  resolvePanelClusterMembership,
  resolvePopoutSourcePanels,
  selectPanelMembers,
  viewCoveredByPoolWindows,
} from './membership';
import { useClusterPopoutStore } from './popOutStore';
import { PopOutPicker } from './PopOutPicker';
import { PopoutAwayBanner } from './PopoutAwayBanner';
import { executeClusterPopout } from './popOutAction';
import { followRefreshJobs } from './usePopoutFollow';
import * as popoutApi from '../../api/clusterPopout';
import * as clusteringApi from '../../api/clustering';
import { beginProgressiveAnalysis, cancelProgressiveAnalysis } from '../../utils/progressiveAnalysis';
import { registerClusterRunner } from '../../utils/clusterRunner';
import { clearPopoutRefillCache } from '../clusterRefill/useClusterRefill';

function makeBamDataset(id: string, label: string, color = '#1f77b4', extra: Partial<Dataset> = {}): Dataset {
  return {
    id,
    label,
    path: '',
    color,
    data_type: 'bam',
    source_identity: `src:${id}`,
    ...extra,
  };
}

function makePanel(id: string, datasetId: string, extra: Partial<PanelConfig> = {}): PanelConfig {
  return {
    id,
    contentType: 'dataset',
    datasetId,
    stateKey: datasetId,
    subTracks: [{ type: 'reads', visible: true }],
    collapsed: false,
    layoutRow: 0,
    ...extra,
  };
}

function makePool(overrides: Partial<ReadPoolDescriptor> = {}): ReadPoolDescriptor {
  return {
    kind: 'cluster',
    version: 1,
    mode: 'follow',
    membership: 'current',
    source_dataset_id: 'wt',
    source_identity: 'src:wt',
    source_paths: ['/data/wt.bam'],
    cluster_ids: [0],
    origin: { chrom: 'chr1', start: 10_000, end: 11_000 },
    fitted_region: { chrom: 'chr1', start: 10_000, end: 12_000 },
    windows: [{ chrom: 'chr1', start: 10_000, end: 11_000 }],
    count: 10,
    fit_count: 8,
    refill_count: 2,
    membership_digest: membershipDigest(['r1', 'r2']),
    generation: 1,
    follow_status: 'active',
    fit_model: {
      patterns: { '0': [1, 0], '1': [0, 1] },
      peak_regions: [{ start: 10_400, end: 10_700, mode: 'accessibility' }],
      subnucleosomal_threshold: 90,
      accessibility_threshold: 0.5,
    },
    ...overrides,
  };
}

function resetStores() {
  useBrowserStore.setState({
    chrom: 'chr1',
    start: 10_000,
    end: 11_400,
    datasets: [],
    panels: [],
    selectedDatasets: new Set(),
    clusterAssignments: {},
    clusterOrder: {},
    clusterGroupLabels: {},
    clusterLabelSpace: {},
    clusterRefillInfo: {},
    clusterRefillRunning: {},
    clusterPreparationSamples: {},
    selectedClusters: {},
    filteredReadIds: {},
    clusterPeakRegions: [{ start: 10_400, end: 10_700, mode: 'accessibility' }],
    clusterPatterns: { 0: [1], 1: [0] },
    clusterCentroids: null,
    clusterPeakWidths: null,
    clusterModelSignature: 'sig-1',
    _historyStack: [],
    _historyPointer: -1,
    activeClusterTreeNodeId: null,
  } as any);
  useReadActionsStore.setState({ excludedReadIds: {} } as any);
  useClusterPopoutStore.setState({ open: false, invokedPanelId: null, initialClusterIds: null });
}

let mounted: Array<{ root: Root; host: HTMLElement }> = [];

function mountElement(el: React.ReactElement) {
  (globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  act(() => { root.render(el); });
  mounted.push({ root, host });
  return host;
}

const byTestId = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

beforeEach(() => {
  clearPopoutRefillCache();
  cancelProgressiveAnalysis();
  registerClusterRunner(null);
  resetStores();
  vi.restoreAllMocks();
});

afterEach(() => {
  clearPopoutRefillCache();
  cancelProgressiveAnalysis();
  registerClusterRunner(null);
  for (const m of mounted) {
    act(() => { m.root.unmount(); });
    m.host.remove();
  }
  mounted = [];
});

describe('membershipDigest & canonicalMembers', () => {
  it('matches Node/Python SHA-256 over canonical newline-joined sorted unique IDs', () => {
    const cases: string[][] = [
      [],
      ['read_a'],
      ['wt_xy_02', 'wt_xonly_00', 'wt_xy_02', 'wt_xonly_01'],
      Array.from({ length: 100 }, (_, i) => `mol_${String(99 - i).padStart(4, '0')}`),
    ];
    for (const ids of cases) {
      const canonical = canonicalMembers(ids);
      const expected = createHash('sha256').update(canonical.join('\n'), 'utf8').digest('hex');
      expect(membershipDigest(ids)).toBe(expected);
    }
  });
});

describe('resolvePopoutSourcePanels (linked vs unlinked owner rule)', () => {
  it('pops linked panels out as separate datasets in the same label space, never pooling or pulling unlinked panels', () => {
    const wt = makeBamDataset('wt', 'WT');
    const ko = makeBamDataset('ko', 'KO');
    const ctrl = makeBamDataset('ctrl', 'Ctrl');
    const pWt = makePanel('p-wt', 'wt', { linkGroup: 'grp-1' });
    const pKo = makePanel('p-ko', 'ko', { linkGroup: 'grp-1' });
    const pCtrl = makePanel('p-ctrl', 'ctrl', { linkGroup: null });
    const state = {
      datasets: [wt, ko, ctrl],
      panels: [pWt, pKo, pCtrl],
      selectedDatasets: new Set<string>(),
      clusterAssignments: {
        wt: { r1: 0, r2: 1 },
        ko: { k1: 0, k2: 1 },
        ctrl: { c1: 0 },
      },
      clusterLabelSpace: { wt: 'joint-1', ko: 'joint-1', ctrl: 'other-2' },
    };

    // Invoked on linked WT panel -> returns BOTH WT and KO panels (not Ctrl).
    expect(resolvePopoutSourcePanels(state, 'p-wt').map(p => p.id)).toEqual(['p-wt', 'p-ko']);
    // Invoked on unlinked Ctrl panel -> returns ONLY Ctrl.
    expect(resolvePopoutSourcePanels(state, 'p-ctrl').map(p => p.id)).toEqual(['p-ctrl']);
    // Invoked from ClusterPanel with WT selected -> expands linkGroup to WT + KO.
    expect(
      resolvePopoutSourcePanels({ ...state, selectedDatasets: new Set(['p-wt']) }, null).map(p => p.id),
    ).toEqual(['p-wt', 'p-ko']);
    // Linked panel in a DIFFERENT label space is NOT included.
    expect(
      resolvePopoutSourcePanels(
        { ...state, clusterLabelSpace: { wt: 'joint-1', ko: 'different-space', ctrl: 'other-2' } },
        'p-wt',
      ).map(p => p.id),
    ).toEqual(['p-wt']);
    // Unselected fallback with two unlinked panels in different label spaces returns ONLY the first anchor (M1).
    expect(
      resolvePopoutSourcePanels(
        {
          ...state,
          panels: [makePanel('p-ctrl', 'ctrl', { linkGroup: null }), makePanel('p-wt', 'wt', { linkGroup: null })],
        },
        null,
      ).map(p => p.id),
    ).toEqual(['p-ctrl']);
  });
});

describe('captureFitModelSnapshot & PopoutAwayBanner fallback', () => {
  it('returns null when clusterModelSignature is invalidated or label space mismatches (H7)', () => {
    useBrowserStore.setState({
      clusterModelSignature: null,
      clusterModelLabelSpace: 'space-b',
      clusterLabelSpace: { wt: 'space-a' },
      clusterPatterns: { 0: [1] },
      clusterPeakRegions: [{ start: 100, end: 200, mode: 'accessibility' }],
    } as any);
    expect(captureFitModelSnapshot(useBrowserStore.getState(), 'wt')).toBeNull();
    useBrowserStore.setState({ clusterModelSignature: 'sig-b' } as any);
    expect(captureFitModelSnapshot(useBrowserStore.getState(), 'wt')).toBeNull();
    useBrowserStore.setState({ clusterLabelSpace: { wt: 'space-b' } } as any);
    expect(captureFitModelSnapshot(useBrowserStore.getState(), 'wt')).not.toBeNull();
  });

  it('PopoutAwayBanner navigates to fitted_region when saved origin does not overlap fitted_region (L3)', () => {
    const ds = makeBamDataset('pop-away', 'WT · Cluster 0', '#ef3a7d', {
      read_pool: makePool({
        origin: { chrom: 'chr1', start: 10_000, end: 11_000 },
        fitted_region: { chrom: 'chr1', start: 11_200, end: 11_500 },
      }),
    });
    const panel = makePanel('p-pop-away', 'pop-away', { popOutOf: 'wt' });
    useBrowserStore.setState({ chrom: 'chr1', start: 30_000, end: 35_000, datasets: [ds], panels: [panel] } as any);
    mountElement(<PopoutAwayBanner dataset={ds} panel={panel} readCount={0} />);
    act(() => { byTestId('popout-away-go-back')?.click(); });
    expect(useBrowserStore.getState().start).toBe(11_200);
    expect(useBrowserStore.getState().end).toBe(11_500);
  });
});

describe('resolvePanelClusterMembership & capability refusals', () => {
  it('respects hidden reads, readFilter, and splits fit vs refill counts', () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    const fitAssigns = { r1: 0, r2: 0, r3: 1 };
    const liveAssigns = { r1: 0, r2: 0, r3: 1, r4: 0, r5: 0 }; // r4 & r5 added by refill
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: liveAssigns },
      clusterRefillInfo: {
        wt: {
          base: fitAssigns,
          written: liveAssigns,
          requestKey: 'k',
          shown: 5,
          matched: 5,
          working: 5,
          maxDistance: 0.5,
        } as any,
      },
      filteredReadIds: { wt: new Set(['r1', 'r2', 'r3', 'r4', 'r5']) },
    } as any);
    useReadActionsStore.setState({ excludedReadIds: { wt: new Set(['r2']) } } as any);

    const info = resolvePanelClusterMembership(
      useBrowserStore.getState(),
      useReadActionsStore.getState().excludedReadIds as any,
      pWt,
    )!;
    expect(info.unsupportedReason).toBeNull();
    expect(info.hasRefill).toBe(true);
    const c0 = info.clusters.find(c => c.clusterId === 0)!;
    // r2 is excluded -> r1 fitted, r4+r5 refilled -> total 3 (1 fitted + 2 refilled)
    expect(c0.fitCount).toBe(1);
    expect(c0.refillCount).toBe(2);
    expect(c0.totalCount).toBe(3);

    const selCurrent = selectPanelMembers(info, [0], 'current');
    expect(selCurrent.members).toEqual(['r1', 'r4', 'r5']);
    expect(selCurrent.fitMembers).toEqual(['r1']);

    const selFit = selectPanelMembers(info, [0], 'fit');
    expect(selFit.members).toEqual(['r1']);
  });

  it('explicitly refuses BigBed, bam_livelift, alt_allele, meta: chrom, and graph panels', () => {
    const p = makePanel('p1', 'd1');
    expect(popoutUnsupportedReason(makeBamDataset('d1', 'BB', '#111', { data_type: 'bigbed' }), p, 'chr1')).toMatch(/native BAM/i);
    expect(popoutUnsupportedReason(makeBamDataset('d1', 'LL', '#111', { data_type: 'bam_livelift' }), p, 'chr1')).toMatch(/live-lift/i);
    expect(popoutUnsupportedReason({ ...makeBamDataset('d1', 'Alt'), alt_allele: { name: 'alt' } } as any, p, 'chr1')).toMatch(/alternate-allele/i);
    expect(popoutUnsupportedReason(makeBamDataset('d1', 'Meta'), p, 'meta:enhancers')).toMatch(/Meta-locus/i);
    expect(popoutUnsupportedReason(makeBamDataset('d1', 'G'), makePanel('p1', 'd1', { graphMemberOf: 'g1' }), 'chr1')).toMatch(/Graph/i);
    expect(popoutUnsupportedReason(makeBamDataset('d1', 'OK'), p, 'chr1')).toBeNull();
  });
});

describe('outside-fitted-region, window coverage, and naming', () => {
  it('detects views outside fitted_region and covered windows accurately', () => {
    const pool = makePool({
      fitted_region: { chrom: 'chr1', start: 10_000, end: 12_000 },
      windows: [{ chrom: 'chr1', start: 10_000, end: 11_000 }],
    });
    expect(popoutOutsideFittedRegion(pool, { chrom: 'chr1', start: 10_500, end: 11_500 })).toBe(false);
    expect(popoutOutsideFittedRegion(pool, { chrom: 'chr1', start: 20_000, end: 25_000 })).toBe(true);
    expect(popoutOutsideFittedRegion(pool, { chrom: 'chr2', start: 10_000, end: 11_000 })).toBe(true);

    expect(viewCoveredByPoolWindows(pool, { chrom: 'chr1', start: 10_100, end: 10_900 })).toBe(true);
    expect(viewCoveredByPoolWindows(pool, { chrom: 'chr1', start: 10_000, end: 11_500 })).toBe(false);
  });

  it('formats dataset labels cleanly and deduplicates collisions', () => {
    const wt = makeBamDataset('wt', 'WT');
    const existing = new Set<string>(['WT']);
    expect(buildPopoutDatasetName(wt, [3], undefined, existing)).toBe('WT · Cluster 3');
    expect(buildPopoutDatasetName(wt, [3], undefined, existing)).toBe('WT · Cluster 3 (2)');
    expect(buildPopoutDatasetName(wt, [0, 2], undefined, existing)).toBe('WT · Clusters 0 + 2');
    expect(buildPopoutDatasetName(wt, [1], { 1: 'Open Enhancer' }, existing)).toBe('WT · Open Enhancer');
  });
});

describe('PopOutPicker & PopoutAwayBanner components', () => {
  it('shows owner defaults (Follow, Include refill, Minimize source), fit+refill counts, and linked preview names', () => {
    const wt = makeBamDataset('wt', 'WT');
    const ko = makeBamDataset('ko', 'KO');
    const pWt = makePanel('p-wt', 'wt', { linkGroup: 'g1' });
    const pKo = makePanel('p-ko', 'ko', { linkGroup: 'g1' });
    const fitWt = { r1: 0, r2: 1 };
    const liveWt = { r1: 0, r2: 1, r3: 0 };
    useBrowserStore.setState({
      datasets: [wt, ko],
      panels: [pWt, pKo],
      clusterAssignments: { wt: liveWt, ko: { k1: 0, k2: 1 } },
      clusterRefillInfo: { wt: { base: fitWt, written: liveWt, requestKey: 'k', shown: 3, matched: 3, working: 3, maxDistance: 0.5 } as any },
      clusterLabelSpace: { wt: 'sp1', ko: 'sp1' },
    } as any);
    useClusterPopoutStore.getState().openPicker({ invokedPanelId: 'p-wt', initialClusterIds: [0] });

    mountElement(<PopOutPicker />);
    expect(byTestId('cluster-popout-dialog')).toBeTruthy();
    expect(byTestId('popout-linked-note')?.textContent).toMatch(/WT, KO/);
    expect((byTestId('popout-mode-follow') as HTMLInputElement).checked).toBe(true);
    expect((byTestId('popout-include-refill') as HTMLInputElement).checked).toBe(true);
    expect((byTestId('popout-minimize-source') as HTMLInputElement).checked).toBe(true);
    expect(byTestId('popout-cluster-row-0')?.textContent).toMatch(/2 fitted \+ 1 refilled/);
    expect(byTestId('popout-preview')?.textContent).toMatch(/WT · Cluster 0/);
    expect(byTestId('popout-preview')?.textContent).toMatch(/KO · Cluster 0/);
  });

  it('PopoutAwayBanner displays Outside the fitted region and navigates back on Go back click', () => {
    const ds = makeBamDataset('pop-1', 'WT · Cluster 0', '#e377c2', {
      read_pool: makePool({ origin: { chrom: 'chr1', start: 10_000, end: 11_400 } }),
    });
    const panel = makePanel('p-pop-1', 'pop-1', { popOutOf: 'wt' });
    useBrowserStore.setState({ chrom: 'chr1', start: 30_000, end: 35_000, datasets: [ds], panels: [panel] } as any);

    mountElement(<PopoutAwayBanner dataset={ds} panel={panel} readCount={0} />);
    expect(byTestId('popout-away-text')?.textContent).toBe('Outside the fitted region');
    act(() => {
      byTestId('popout-away-go-back')?.click();
    });
    expect(useBrowserStore.getState().start).toBe(10_000);
    expect(useBrowserStore.getState().end).toBe(11_400);
  });
});

describe('executeClusterPopout & single-step Undo/Redo', () => {
  it('inserts pop-out panels with popOutOf, minimizes source, targets children, and records reversible undo', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: { r1: 0, r2: 0, r3: 1, r4: 1 } },
    } as any);

    const ds0 = makeBamDataset('wt_c0', 'WT · Cluster 0', '#1f77b4', {
      read_pool: makePool({ cluster_ids: [0], count: 2, fit_count: 2, refill_count: 0, membership_digest: membershipDigest(['r1', 'r2']) }),
    });
    const ds1 = makeBamDataset('wt_c1', 'WT · Cluster 1', '#ff7f0e', {
      read_pool: makePool({ cluster_ids: [1], count: 2, fit_count: 2, refill_count: 0, membership_digest: membershipDigest(['r3', 'r4']) }),
    });
    vi.spyOn(popoutApi, 'popOutClustersApi').mockResolvedValue({
      success: true,
      datasets: [ds0, ds1],
      pools: [
        {
          dataset_id: 'wt_c0', label: ds0.label, color: ds0.color,
          count: 2, fit_count: 2, refill_count: 0,
          membership_digest: ds0.read_pool!.membership_digest,
          read_pool: ds0.read_pool!,
          members: ['r1', 'r2'], starting_members: ['r1', 'r2'], fit_members: ['r1', 'r2'],
          windows: [ds0.read_pool!.origin],
        },
        {
          dataset_id: 'wt_c1', label: ds1.label, color: ds1.color,
          count: 2, fit_count: 2, refill_count: 0,
          membership_digest: ds1.read_pool!.membership_digest,
          read_pool: ds1.read_pool!,
          members: ['r3', 'r4'], starting_members: ['r3', 'r4'], fit_members: ['r3', 'r4'],
          windows: [ds1.read_pool!.origin],
        },
      ],
    });

    const result = await executeClusterPopout({
      invokedPanelId: 'p-wt',
      clusterIds: [0, 1],
      combine: 'separate',
      mode: 'follow',
      membership: 'current',
      minimizeSource: true,
    });

    expect(result.datasets.map(d => d.id)).toEqual(['wt_c0', 'wt_c1']);
    const after = useBrowserStore.getState();
    const srcPanel = after.panels.find(p => p.id === 'p-wt')!;
    expect(srcPanel.collapsed).toBe(true);
    const childPanels = after.panels.filter(p => p.datasetId === 'wt_c0' || p.datasetId === 'wt_c1');
    expect(childPanels).toHaveLength(2);
    expect(childPanels.every(p => p.popOutOf === 'wt' && !p.collapsed)).toBe(true);
    // Source is excluded from selectedDatasets so the next joint fit targets only the pop-outs.
    expect([...after.selectedDatasets].sort()).toEqual(childPanels.map(p => p.id).sort());

    // Single undo step with createdDatasets carrying read_pool_payload for Redo restore.
    expect(after._historyStack).toHaveLength(2); // baseline + pop-out step
    const beforeSnap = after._historyStack[0];
    const afterSnap = after._historyStack[1];
    expect(afterSnap.createdDatasets?.map(d => d.id)).toEqual(['wt_c0', 'wt_c1']);
    expect(afterSnap.createdDatasets?.[0].read_pool_payload?.members).toEqual(['r1', 'r2']);
    // Undo closes the pop-outs; Redo reopens them via read_pool_payload.
    expect(datasetChangesBetween(after._historyStack, 1, 0).close.map(d => d.id)).toEqual(['wt_c0', 'wt_c1']);
    expect(datasetChangesBetween(after._historyStack, 0, 1).reopen.map(d => d.id)).toEqual(['wt_c0', 'wt_c1']);

    // History jump across creation AND closure cancels intermediate transitions so deleted pop-out is not resurrected (L2).
    const closedSnap = { ...afterSnap, createdDatasets: undefined, closedDatasets: [afterSnap.createdDatasets![0]] };
    const stack3 = [beforeSnap, afterSnap, closedSnap];
    const jumpBack = datasetChangesBetween(stack3, 2, 0);
    expect(jumpBack.reopen).toEqual([]);
    expect(jumpBack.close.map(d => d.id)).toEqual(['wt_c1']);
  });
});

describe('followRefreshJobs, cluster colour-bar menu, and Plots poolGen cache key', () => {
  it('plans Follow refresh only when zoomed out within fitted region (skips Freeze, Paused, covered, outside)', () => {
    const wt = makeBamDataset('wt', 'WT');
    const dFollow = makeBamDataset('pop-follow', 'WT · Cluster 0', '#1f77b4', { read_pool: makePool({ mode: 'follow' }) });
    const dFreeze = makeBamDataset('pop-freeze', 'WT · Cluster 1', '#ff7f0e', { read_pool: makePool({ mode: 'freeze' }) });
    const dPaused = makeBamDataset('pop-paused', 'WT · Cluster 2', '#2ca02c', { read_pool: makePool({ mode: 'follow', follow_status: 'paused' }) });
    useBrowserStore.setState({
      chrom: 'chr1',
      start: 10_000,
      end: 11_800, // extends past pool.windows (10_000..11_000), still overlaps fitted_region (10_000..12_000)
      datasets: [wt, dFollow, dFreeze, dPaused],
      panels: [
        makePanel('p-wt', 'wt', { collapsed: true }),
        makePanel('p-follow', 'pop-follow', { popOutOf: 'wt' }),
        makePanel('p-freeze', 'pop-freeze', { popOutOf: 'wt' }),
        makePanel('p-paused', 'pop-paused', { popOutOf: 'wt' }),
      ],
    } as any);

    const jobs = followRefreshJobs(useBrowserStore.getState(), {}, { ready: true, revision: 0 });
    expect(jobs.map(j => j.datasetId)).toEqual(['pop-follow']);

    // Inside covered window -> 0 jobs.
    useBrowserStore.setState({ start: 10_100, end: 10_900 } as any);
    expect(followRefreshJobs(useBrowserStore.getState(), {}, { ready: true, revision: 0 })).toEqual([]);

    // Outside fitted region -> 0 jobs.
    useBrowserStore.setState({ start: 30_000, end: 35_000 } as any);
    expect(followRefreshJobs(useBrowserStore.getState(), {}, { ready: true, revision: 0 })).toEqual([]);
  });

  it('offers quick & picker pop-out actions when right-clicking the read track cluster colour bar', () => {
    const entries = buildReadMenu({
      readId: 'r1',
      footprint: null,
      readSelected: false,
      selectedCount: 0,
      hasReadFilter: false,
      excludedCount: 0,
      readHighlighted: false,
      anyHighlight: false,
      isMac: true,
      bamReads: true,
      clusterBar: { clusterId: 2, label: 'Cluster 2' },
    });
    const actions = entries.filter(e => e.kind === 'item').map(e => (e as any).action);
    expect(actions).toContain('pop-out-cluster-now');
    expect(actions).toContain('pop-out-cluster-picker');
  });

  it('invalidates Plots Follow targetKey when a pop-out dataset poolGen increments', () => {
    const k1 = targetKey({
      chrom: 'chr1', start: 10_000, end: 11_400, genome: 'hg38',
      panels: [{ key: 'pop-1', datasetId: 'pop-1', label: 'WT · Cluster 0', poolGen: 1 }],
    });
    const k2 = targetKey({
      chrom: 'chr1', start: 10_000, end: 11_400, genome: 'hg38',
      panels: [{ key: 'pop-1', datasetId: 'pop-1', label: 'WT · Cluster 0', poolGen: 2 }],
    });
    expect(k1).not.toBe(k2);
  });
});

describe('preview-only pop-out guard and full refill membership', () => {
  it('blocks popping out from a stopped preview-only fit and offers Finish clustering for all reads', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt',
          result_key: 'wt',
          chrom: 'chr1',
          start: 10_000,
          end: 11_400,
          method: 'displayed_reads_v1',
          sample_seed: 'seed',
          target_names: 200,
          selected_names: 200,
          total_alignments: 200,
          prepared_reads: 200,
          used: 2,
          fingerprint: 'display:1:wt',
        },
      },
    } as any);

    const runSpy = vi.fn(async () => {
      // Simulate full clustering replacing the preview fit with full sampled fit.
      useBrowserStore.setState({
        clusterAssignments: { wt: { r1: 0, r2: 1, r3: 0, r4: 1 } },
        clusterPreparationSamples: {
          wt: {
            dataset_id: 'wt',
            result_key: 'wt',
            chrom: 'chr1',
            start: 10_000,
            end: 11_400,
            method: 'bottom_k_qname_v1',
            sample_seed: 'seed',
            target_names: 4,
            selected_names: 4,
            total_alignments: 4,
            prepared_reads: 4,
            used: 4,
            fingerprint: 'full:1',
          },
        },
      } as any);
    });
    registerClusterRunner(runSpy);

    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi');
    useClusterPopoutStore.getState().openPicker({ invokedPanelId: 'p-wt', initialClusterIds: [0] });
    mountElement(<PopOutPicker />);

    expect(byTestId('popout-preview-warning')?.textContent).toContain(
      'Popping out from the preview (200 displayed reads) — finish clustering for all reads?',
    );
    expect(byTestId('popout-finish-clustering-button')).toBeTruthy();
    expect(byTestId('popout-confirm-button')?.textContent).toBe('Finish clustering for all reads');

    // Clicking the Finish button triggers full clustering (never pops out the preview).
    await act(async () => {
      byTestId('popout-finish-clustering-button')?.click();
    });
    expect(runSpy).toHaveBeenCalledWith({ skipPreview: true, fullPopulation: true });
    expect(popSpy).not.toHaveBeenCalled();
    expect(byTestId('popout-preview-warning')).toBeNull();
  });

  it('refuses executeClusterPopout on a preview-only fit when full clustering cannot complete', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'displayed_reads_v1', sample_seed: 's', target_names: 50,
          selected_names: 50, total_alignments: 50, prepared_reads: 50, used: 2, fingerprint: 'display:1:wt',
        },
      },
    } as any);
    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi');
    await expect(executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0] }))
      .rejects.toThrow(/Cannot pop out from the preview/i);
    expect(popSpy).not.toHaveBeenCalled();
  });

  it('waits for an in-flight cluster refinement before materializing a pop-out', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'displayed_reads_v1', sample_seed: 's', target_names: 2,
          selected_names: 2, total_alignments: 2, prepared_reads: 2, used: 2, fingerprint: 'display:1:wt',
        },
      },
    } as any);

    const run = beginProgressiveAnalysis('cluster', ['wt']);
    run.refine();

    const ds0 = makeBamDataset('wt_c0', 'WT · Cluster 0', '#1f77b4', {
      read_pool: makePool({ cluster_ids: [0], count: 3, fit_count: 3, refill_count: 0, membership_digest: membershipDigest(['r1', 'r3', 'r4']) }),
    });
    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi').mockResolvedValue({
      success: true,
      datasets: [ds0],
      pools: [{
        dataset_id: 'wt_c0', label: ds0.label, color: ds0.color, count: 3, fit_count: 3, refill_count: 0,
        membership_digest: ds0.read_pool!.membership_digest, read_pool: ds0.read_pool!,
        members: ['r1', 'r3', 'r4'], starting_members: ['r1', 'r3', 'r4'], fit_members: ['r1', 'r3', 'r4'],
        windows: [ds0.read_pool!.origin],
      }],
    });

    const popPromise = executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0] });
    // Must not call popOutClustersApi while refinement is still running!
    await new Promise(r => setTimeout(r, 20));
    expect(popSpy).not.toHaveBeenCalled();

    // Complete full refinement replacing preview assignments with full fit.
    run.commit(() => {
      useBrowserStore.setState({
        clusterAssignments: { wt: { r1: 0, r2: 1, r3: 0, r4: 0 } },
        clusterPreparationSamples: {},
      } as any);
    });
    run.complete();
    run.dispose();

    const res = await popPromise;
    expect(popSpy).toHaveBeenCalledTimes(1);
    expect(Object.keys(popSpy.mock.calls[0][0].sources[0].assignments ?? {}).sort()).toEqual(['r1', 'r2', 'r3', 'r4']);
    expect(res.datasets[0].read_pool?.count).toBe(3);
  });

  it('runs full working-set refill before pop-out on a sampled fit even when no cluster is hidden', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      activeColormap: { ...useBrowserStore.getState().activeColormap, qualityFilters: [] },
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterFocus: {}, // no cluster hidden!
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPatterns: {},
      clusterCentroids: { 0: [1, 0], 1: [0, 1] },
      clusterPeakWidths: [2],
      clusterPeakRegions: [{ start: 10_400, end: 10_700, mode: 'accessibility' }],
      clusterLabelSpace: { wt: 'fit:1' },
      clusterModelLabelSpace: 'fit:1',
      clusterModelSignature: 'sig-1',
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'bottom_k_qname_v1', sample_seed: 'seed', target_names: 2,
          selected_names: 2, total_alignments: 100, prepared_reads: 2, used: 2, fingerprint: 'fp-1',
        },
      },
    } as any);

    const assignSpy = vi.spyOn(clusteringApi, 'assignToClusters').mockResolvedValue({
      results: {
        wt: {
          assignments: { r1: 0, r2: 1, r3: 0, r4: 0, r5: 0, r6: 1 },
          cluster_counts: { 0: 4, 1: 2 },
          working_count: 6,
        },
      },
    } as any);

    const ds0 = makeBamDataset('wt_c0', 'WT · Cluster 0', '#1f77b4', {
      read_pool: makePool({ cluster_ids: [0], count: 4, fit_count: 1, refill_count: 3, membership_digest: membershipDigest(['r1', 'r3', 'r4', 'r5']) }),
    });
    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi').mockResolvedValue({
      success: true,
      datasets: [ds0],
      pools: [{
        dataset_id: 'wt_c0', label: ds0.label, color: ds0.color, count: 4, fit_count: 1, refill_count: 3,
        membership_digest: ds0.read_pool!.membership_digest, read_pool: ds0.read_pool!,
        members: ['r1', 'r3', 'r4', 'r5'], starting_members: ['r1', 'r3', 'r4', 'r5'], fit_members: ['r1'],
        windows: [ds0.read_pool!.origin],
      }],
    });

    await executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0], membership: 'current' });
    expect(assignSpy).toHaveBeenCalledTimes(1);
    expect(popSpy).toHaveBeenCalledTimes(1);
    const sent = popSpy.mock.calls[0][0].sources[0];
    // Full refill membership (4 reads in C0) sent, not just fit (1 read in C0)!
    expect(Object.entries(sent.assignments ?? {}).filter(([, c]) => c === 0).map(([id]) => id).sort())
      .toEqual(['r1', 'r3', 'r4', 'r5']);
    expect(Object.keys(sent.fit_assignments ?? {}).sort()).toEqual(['r1', 'r2']);
  });

  it('aborts without restarting clustering if an awaited refinement is cancelled', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'displayed_reads_v1', sample_seed: 's', target_names: 2,
          selected_names: 2, total_alignments: 2, prepared_reads: 2, used: 2, fingerprint: 'display:1:wt',
        },
      },
    } as any);
    const runSpy = vi.fn(async () => {});
    registerClusterRunner(runSpy);
    const run = beginProgressiveAnalysis('cluster', ['wt']);
    run.refine();

    const popPromise = executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0] });
    useBrowserStore.setState({ clusterK: 6 } as any); // cancels refinement
    await expect(popPromise).rejects.toThrow(/stopped before finishing/i);
    expect(runSpy).not.toHaveBeenCalled();
    run.dispose();
  });

  it('fails explicitly rather than silently falling back to fit-only when refill fails on a sampled fit', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      activeColormap: { ...useBrowserStore.getState().activeColormap, qualityFilters: [] },
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPatterns: {},
      clusterCentroids: { 0: [1, 0], 1: [0, 1] },
      clusterPeakWidths: [2],
      clusterPeakRegions: [{ start: 10_400, end: 10_700, mode: 'accessibility' }],
      clusterLabelSpace: { wt: 'fit:1' },
      clusterModelLabelSpace: 'fit:1',
      clusterModelSignature: 'sig-1',
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'bottom_k_qname_v1', sample_seed: 'seed', target_names: 2,
          selected_names: 2, total_alignments: 100, prepared_reads: 2, used: 2, fingerprint: 'fp-1',
        },
      },
    } as any);
    vi.spyOn(clusteringApi, 'assignToClusters').mockRejectedValue(new Error('network error'));
    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi');
    await expect(executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0], membership: 'current' }))
      .rejects.toThrow(/Fill from all reads failed/i);
    expect(popSpy).not.toHaveBeenCalled();
  });

  it('refills full working set on displayed_only_v1 fits (where total_alignments equals selected_names)', async () => {
    const wt = makeBamDataset('wt', 'WT');
    const pWt = makePanel('p-wt', 'wt');
    useBrowserStore.setState({
      datasets: [wt],
      panels: [pWt],
      activeColormap: { ...useBrowserStore.getState().activeColormap, qualityFilters: [] },
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterAssignments: { wt: { r1: 0, r2: 1 } },
      clusterPatterns: {},
      clusterCentroids: { 0: [1, 0], 1: [0, 1] },
      clusterPeakWidths: [2],
      clusterPeakRegions: [{ start: 10_400, end: 10_700, mode: 'accessibility' }],
      clusterLabelSpace: { wt: 'fit:disp' },
      clusterModelLabelSpace: 'fit:disp',
      clusterModelSignature: 'sig-disp',
      readTrackStatus: {
        wt: {
          datasetId: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          loading: false, fetchFailed: false, warning: null, zoomedOut: false, stale: false,
          displayed: 2, working: 2, inScope: 2, overlapping: 2, spanning: 2, strand: null,
          // Saved displayed_only_v1 viewports use a named decode (samplingLevel: 0, working === selected_names):
          // pop-out must STILL run full working-set refill to grab all matching reads from the BAM.
          samplingLevel: 0,
        },
      },
      clusterPreparationSamples: {
        wt: {
          dataset_id: 'wt', result_key: 'wt', chrom: 'chr1', start: 10_000, end: 11_400,
          method: 'displayed_only_v1', sample_seed: 'seed', target_names: 2,
          selected_names: 2, total_alignments: 2, prepared_reads: 2, used: 2, fingerprint: 'display:1:wt',
        },
      },
    } as any);

    const pre = resolvePanelClusterMembership(useBrowserStore.getState(), {}, pWt);
    expect(pre?.isPreviewFit).toBe(false);
    expect(pre?.isSampledWithoutRefill).toBe(true);

    const assignSpy = vi.spyOn(clusteringApi, 'assignToClusters').mockResolvedValue({
      results: {
        wt: {
          assignments: { r1: 0, r2: 1, r3: 0, r4: 0, r5: 0 },
          cluster_counts: { 0: 4, 1: 1 },
          working_count: 5,
        },
      },
    } as any);

    const ds0 = makeBamDataset('wt_c0', 'WT · Cluster 0', '#1f77b4', {
      read_pool: makePool({ cluster_ids: [0], count: 4, fit_count: 1, refill_count: 3, membership_digest: membershipDigest(['r1', 'r3', 'r4', 'r5']) }),
    });
    const popSpy = vi.spyOn(popoutApi, 'popOutClustersApi').mockResolvedValue({
      success: true,
      datasets: [ds0],
      pools: [{
        dataset_id: 'wt_c0', label: ds0.label, color: ds0.color, count: 4, fit_count: 1, refill_count: 3,
        membership_digest: ds0.read_pool!.membership_digest, read_pool: ds0.read_pool!,
        members: ['r1', 'r3', 'r4', 'r5'], starting_members: ['r1', 'r3', 'r4', 'r5'], fit_members: ['r1'],
        windows: [ds0.read_pool!.origin],
      }],
    });

    await executeClusterPopout({ invokedPanelId: 'p-wt', clusterIds: [0], membership: 'current' });
    expect(assignSpy).toHaveBeenCalledTimes(1);
    expect(popSpy).toHaveBeenCalledTimes(1);
    const sent = popSpy.mock.calls[0][0].sources[0];
    expect(Object.entries(sent.assignments ?? {}).filter(([, c]) => c === 0).map(([id]) => id).sort())
      .toEqual(['r1', 'r3', 'r4', 'r5']);
  });
});
