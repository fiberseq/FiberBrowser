import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import {
  activeClusterRefinement,
  beginProgressiveAnalysis,
  cancelProgressiveAnalysis,
  displayedScope,
  needsDisplayPreview,
  useAnalysisProgress,
  waitForActiveClusterRefinement,
} from './progressiveAnalysis';

const baseline = useBrowserStore.getState();

beforeEach(() => useBrowserStore.setState({
  ...baseline,
  chrom: 'chr1',
  start: 100,
  end: 200,
  panels: [{ id: 'p', datasetId: 'ds', stateKey: 'ds', contentType: 'dataset' } as any],
  activeClusterTreeNodeId: null,
  clusterAssignments: {},
  readSortOrder: {},
  clusterOrder: {},
  clusterFocus: {},
  filteredReadIds: {},
  selectedClusters: {},
  jupyterReadOrder: {},
}));

afterEach(() => {
  cancelProgressiveAnalysis();
  useBrowserStore.setState(baseline);
});

describe('progressive analysis ownership', () => {
  it.each(['selectedPeaks', 'selectedFeatures', 'clusterPeakMode'] as const)('whole-view refinement stops when %s changes and names peaks/features', field => {
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    run.refine();
    const changes = { selectedPeaks: new Set([1]), selectedFeatures: [{ kind: 'hub', id: 'hit' }], clusterPeakMode: 'nuc' };
    useBrowserStore.setState({ [field]: changes[field] } as never);
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain('the selected peaks or features changed');
    expect(run.commit(() => { throw Error('stale whole-view result'); })).toBe(false);
    run.dispose();
  });

  it('intersects displayed IDs with the full scope, including empty scopes', () => {
    expect(displayedScope(['a', 'a', 'b'], ['b', 'c'])).toEqual(['b']);
    expect(displayedScope(['a'], [])).toEqual([]);
    expect(displayedScope(undefined)).toEqual([]);
    // H3: qualified native multi-library rows carry QNAME via aliasKeys while preserving exact qualified IDs.
    expect(
      displayedScope(
        ['alignment-record:v1:libA:shared', 'alignment-record:v1:libB:shared', 'alignment-record:v1:libA:other'],
        ['shared'],
        {
          'alignment-record:v1:libA:shared': ['shared', 'alignment-record:v1:libA:shared'],
          'alignment-record:v1:libB:shared': ['shared', 'alignment-record:v1:libB:shared'],
          'alignment-record:v1:libA:other': ['other', 'alignment-record:v1:libA:other'],
        },
      ),
    ).toEqual(['alignment-record:v1:libA:shared', 'alignment-record:v1:libB:shared']);
  });

  it('leaves unready panels intact and avoids duplicate fits of an explicit complete scope', () => {
    expect(needsDisplayPreview([{ shown: ['a'] }, { shown: [] }])).toBe(false);
    expect(needsDisplayPreview([{ shown: ['a'], full: ['a', 'a'] }])).toBe(false);
    expect(needsDisplayPreview([{ shown: ['a'], full: ['a', 'b'] }])).toBe(true);
    expect(needsDisplayPreview([{ shown: ['a'] }])).toBe(true);
    expect(needsDisplayPreview([{ shown: ['a'] }, { shown: [], loadedEmpty: true }])).toBe(true);
    expect(needsDisplayPreview([{ shown: ['a'], ready: true }, { shown: [], loadedEmpty: true, ready: true }])).toBe(true);
    expect(needsDisplayPreview([{ shown: ['a'], ready: false }, { shown: [], loadedEmpty: true, ready: true }])).toBe(false);
    expect(needsDisplayPreview([{ shown: ['a'], ready: true }, { shown: ['b'], ready: false }])).toBe(false);
    expect(needsDisplayPreview([{ shown: ['a'], full: ['a'] }, { shown: [], loadedEmpty: true }])).toBe(false);
    expect(needsDisplayPreview([{ shown: [], loadedEmpty: true }, { shown: [], loadedEmpty: true }])).toBe(false);
  });

  it('keeps a preview through display refetches and benign pan/zoom, and permits its own full replacement', async () => {
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    expect(activeClusterRefinement()?.keys).toEqual(['ds']);
    expect(run.commit(() => useBrowserStore.setState({
      clusterAssignments: { ds: { a: 0 } },
      clusterCentroids: { 0: [1, 0] },
      clusterPeakRegions: [{ start: 120, end: 160, mode: 'accessibility' }],
      activeClusterTreeNodeId: 'child',
    }))).toBe(true);
    run.refine();
    expect(activeClusterRefinement()?.refining).toBe(true);

    // Benign display refetch + small pan + zoom inside loaded window via setViewport must NOT cancel refinement!
    useBrowserStore.setState({ activeReadIds: { ds: ['a', 'b'] } });
    useBrowserStore.getState().setViewport('chr1', 120, 220);
    expect(run.signal.aborted).toBe(false);
    expect(run.current()).toBe(true);

    useBrowserStore.getState().setViewport('chr1', 130, 190);
    expect(run.signal.aborted).toBe(false);
    expect(run.current()).toBe(true);

    // Non-input UI interactions (readSortOrder, clusterOrder, selectedClusters, clusterFocus) must NOT cancel non-subcluster refinement.
    useBrowserStore.setState({
      readSortOrder: { ds: ['b', 'a'] },
      clusterOrder: { ds: [0] },
      selectedClusters: { ds: new Set([0]) },
      clusterFocus: { ds: new Set([0]) },
    });
    expect(run.signal.aborted).toBe(false);
    expect(run.current()).toBe(true);

    const waited = waitForActiveClusterRefinement();
    expect(run.commit(() => useBrowserStore.setState({ clusterAssignments: { ds: { a: 1, b: 0 } } }))).toBe(true);
    run.complete();
    run.dispose();
    expect(await waited).toBe('completed');
    expect(useAnalysisProgress.getState().progress).toBeNull();
    expect(activeClusterRefinement()).toBeNull();
  });

  it.each([
    ['jump', { start: 5000, end: 5100 }, 'the locus changed'],
    ['chrom', { chrom: 'chr2', start: 100, end: 200 }, 'the locus changed'],
    ['branch', { activeClusterTreeNodeId: 'other' }, 'the clusters changed'],
    ['filter', { filteredReadIds: { ds: new Set(['a']) } }, 'the read filters changed'],
    ['restore', { _lastRestoreTime: Date.now() + 1 }, 'the workspace state was restored'],
    ['child', { clusterTreeNodes: {} }, 'the clusters changed'],
    ['settings', { clusterK: 7 }, 'the clustering settings changed'],
  ] as const)('aborts cluster refinement after %s and reports %s', (_label, patch, expectedReason) => {
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    run.refine();
    useBrowserStore.setState(patch as never);
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain(expectedReason);
    expect(run.commit(() => { throw Error('stale commit'); })).toBe(false);
    run.dispose();
  });

  it('aborts subcluster refinement when selectedClusters or clusterFocus changes', () => {
    const run = beginProgressiveAnalysis('cluster', ['ds'], { subcluster: true });
    run.refine();
    useBrowserStore.setState({ selectedClusters: { ds: new Set([1]) } });
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain('the clusters changed');
    run.dispose();
  });

  it('ignores identical notebook-order polling but cancels a new notebook order for sort', () => {
    useBrowserStore.setState({ jupyterReadOrder: { ds: [] } });
    const run = beginProgressiveAnalysis('sort', ['ds']);
    run.refine();
    useBrowserStore.getState().setJupyterReadOrder({});
    expect(run.current()).toBe(true);
    useBrowserStore.getState().setJupyterReadOrder({ ds: ['b', 'a'] });
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain('the read order changed');
    run.dispose();
  });

  it('a newer sort cancels clustering and old cleanup cannot clear the new owner', () => {
    const old = beginProgressiveAnalysis('cluster', ['ds']);
    old.refine();
    const next = beginProgressiveAnalysis('sort', ['ds']);
    expect(old.signal.aborted).toBe(true);
    old.dispose();
    old.complete();
    expect(next.current()).toBe(true);
    next.dispose();
  });
});

describe('why a run stopped (specific change reasons)', () => {
  it('says the locus changed when a panel jumps outside the loaded window', () => {
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    useBrowserStore.setState({ start: 5000, end: 5100 });
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toBe(
      'Stopped: the locus changed before it finished, so nothing was applied. Cluster again here.',
    );
    run.dispose();
  });

  it('says so for a sort refinement too, and names specific setting/filter changes', () => {
    const sort = beginProgressiveAnalysis('sort', ['ds']);
    sort.refine();
    useBrowserStore.setState({
      panels: [{
        id: 'p', datasetId: 'ds', stateKey: 'ds', contentType: 'dataset',
        viewportOverride: { chrom: 'chr1', start: 500, end: 900 },
      } as any],
    });
    expect(useAnalysisProgress.getState().progress?.text).toMatch(/locus changed, so the result shown is the preview\. Sort again here\./);
    sort.dispose();

    const other = beginProgressiveAnalysis('cluster', ['ds']);
    useBrowserStore.setState({ clusterK: 7 } as any);
    expect(other.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toBe(
      'Stopped: the clustering settings changed before it finished, so nothing was applied. Cluster again.',
    );
    other.dispose();
  });

  it('a sort over two panels stops when one of them moves away, and says the locus changed', () => {
    useBrowserStore.setState({
      navigationMode: 'perPanel',
      panels: [
        { id: 'p', datasetId: 'ds', stateKey: 'ds', contentType: 'dataset', viewportOverride: { chrom: 'chr1', start: 100, end: 200 } } as any,
        { id: 'q', datasetId: 'ds', stateKey: 'ds:copy', contentType: 'dataset', viewportOverride: { chrom: 'chr1', start: 100, end: 200 } } as any,
      ],
    });
    const run = beginProgressiveAnalysis('sort', ['ds', 'ds:copy']);
    useBrowserStore.setState(s => ({
      panels: s.panels.map(p => p.id === 'q' ? { ...p, viewportOverride: { chrom: 'chr1', start: 5000, end: 5100 } } : p),
    }));
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain('the locus changed');
    run.dispose();
  });

  it('a filter change stops a sort and says the read filters changed', () => {
    const run = beginProgressiveAnalysis('sort', ['ds']);
    useBrowserStore.setState({ filteredReadIds: { ds: new Set(['a']) } });
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toBe(
      'Stopped: the read filters changed before it finished, so nothing was applied. Sort again.',
    );
    run.dispose();
  });

  it('multiple consecutive pans staying inside the prefetched loaded window keep refinement alive', () => {
    useBrowserStore.setState({ chrom: 'chr1', start: 1000, end: 1100, prefetchMultiplier: 10 } as any);
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    run.refine();
    for (let s = 1050; s <= 1250; s += 50) {
      useBrowserStore.setState({ chrom: 'chr1', start: s, end: s + 100 } as any);
    }
    expect(run.signal.aborted).toBe(false);
    expect(run.current()).toBe(true);
    run.complete();
    run.dispose();
  });

  it('filtering to an explicit empty set cancels refinement, while changing focus on full cluster run does not', () => {
    useBrowserStore.setState({
      activeClusterTreeNodeId: 'root',
      clusterTreeNodes: {
        root: { id: 'root', parentId: null, name: 'All reads', assignments: { ds: { r1: 0, r2: 1 } }, focus: {} },
      },
      clusterAssignments: { ds: { r1: 0, r2: 1 } },
    } as any);
    const run = beginProgressiveAnalysis('cluster', ['ds']);
    run.refine();
    // Updating focus on the active tree node must NOT cancel an ordinary full-population cluster run.
    useBrowserStore.getState().setClusterFocus('ds', new Set([0]));
    expect(run.signal.aborted).toBe(false);
    // Applying an empty read filter (0 reads pass) MUST cancel with 'filters'.
    useBrowserStore.setState({ filteredReadIds: { ds: new Set<string>() } });
    expect(run.signal.aborted).toBe(true);
    expect(useAnalysisProgress.getState().progress?.text).toContain('the read filters changed');
    run.dispose();
  });

  it('displayed-only toolbar runs abort immediately on display cap, backgroundReadCap, or pin changes (Round 16 H2/M4)', async () => {
    const { useReadActionsStore } = await import('../stores/readActionsStore');
    const r1 = beginProgressiveAnalysis('cluster', ['ds'], { displayedOnly: true });
    useBrowserStore.setState({ downsampleCount: 123 } as any);
    expect(r1.signal.aborted).toBe(true);
    r1.dispose();

    const r2 = beginProgressiveAnalysis('cluster', ['ds'], { displayedOnly: true });
    useBrowserStore.setState({ backgroundReadCap: 250 } as any);
    expect(r2.signal.aborted).toBe(true);
    r2.dispose();

    const r3 = beginProgressiveAnalysis('cluster', ['ds'], { displayedOnly: true });
    useReadActionsStore.getState().pulseReads(['pinned_r1']);
    expect(r3.signal.aborted).toBe(true);
    r3.dispose();
    useReadActionsStore.getState().reset();

    // Round 17 H2: resizing / changing displayed membership immediately aborts a displayed-only toolbar run.
    useBrowserStore.setState({ activeReadIds: { ds: ['r', 'a'] } } as any);
    const r4 = beginProgressiveAnalysis('cluster', ['ds'], {
      displayedOnly: true,
      displayedScopeForKey: (st, key) => displayedScope(st.activeReadIds?.[key], undefined, st.activeReadKeys?.[key]),
    });
    useBrowserStore.setState({ activeReadIds: { ds: ['r'] } } as any);
    expect(r4.signal.aborted).toBe(true);
    r4.dispose();

    // Round 17 M6: prototype property names like constructor/toString/__proto__ do not crash displayedScope.
    expect(displayedScope(['constructor', 'toString', '__proto__'], ['constructor', 'toString'], Object.create(null)))
      .toEqual(['constructor', 'toString']);
  });
});
