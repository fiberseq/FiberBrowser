import { readPolicyKeyOf } from '../../../utils/readPolicyKey';
import { useSplitPanelStore } from '../../../stores/splitPanelStore';
import { useReadActionsStore } from '../../../stores/readActionsStore';
import { newLabelSpace } from '../../../stores/sharedClusterOrder';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { clusterMatchedViews, type MatchedClusterResponse } from '../../../api/clustering';
import { useBrowserStore } from '../../../stores/browserStore';
import type { PeakMode } from '../../../types';
import { seedHistoryBaseline } from '../../../stores/historySlice';
import {
  comparisonViews,
  matchedFeaturePairs,
  summarizeComparison,
  comparisonPanelScope,
  scopeDigest,
  TECHNICAL_SEPARATION_NMI,
  viewFeatures,
  type ComparisonSummaryRow,
  type ComparisonView,
} from '../../../utils/haplotypeComparison';
import { AnalysisButton } from '../shared';
import { guardDestructiveActionWithContext } from '../../../features/checkpoints/autoCheckpoint';
import { releaseProtectionToken } from '../../../api/checkpoints';
import { workspaceHasExistingClustering } from '../../../features/checkpoints/summary';

type ComparisonMode = 'separate' | 'joint';

const MATCHED_VIEW_METHODS = new Set(['combinatorial', 'binary', 'kmeans', 'minibatch']);
// The toolbar Cluster group's names for its methods.
const METHOD_LABELS: Record<string, string> = {
  combinatorial: 'Combinatorial', binary: 'Combinatorial', kmeans: 'K-means (exact)', minibatch: 'K-means (fast)',
  hdbscan: 'HDBSCAN', agglom: 'Hierarchical',
};

interface CachedResult {
  response: MatchedClusterResponse;
  summary: ComparisonSummaryRow[];
  /** The panels' read scopes it was computed on (scopeDigest). */
  scopeKey?: string;
}

const fmtNmi = (value: number | null | undefined) => (value == null ? '—' : value.toFixed(2));

/**
 * Clustering for an open haplotype comparison: cluster each view on its own,
 * or co-cluster both on their matched features (feature i of View 1 with
 * feature i of View 2) so a state means the same thing in both views and its
 * share can be compared.
 */
export function HaplotypeClusteringControls() {
  const {
    panels, chrom, start, end, clusterTreeNodes, activeClusterTreeNodeId,
    peakRules, peaksByRule, selectedPeaks, peakModes, filteredReadIds, clusterFocus, clusterAssignments, jupyterReadFilter,
    clusterMethod, clusterK, analysisSampleCount, analysisSampleSeed,
    subnucleosomalThreshold, accessibilityThreshold, datasets,
  } = useBrowserStore(useShallow(state => ({
    panels: state.panels,
    chrom: state.chrom,
    peakRules: state.peakRules,
    peaksByRule: state.peaksByRule,
    selectedPeaks: state.selectedPeaks,
    peakModes: state.peakModes,
    filteredReadIds: state.filteredReadIds,
    clusterFocus: state.clusterFocus,
    clusterAssignments: state.clusterAssignments,
    jupyterReadFilter: state.jupyterReadFilter,
    start: state.start,
    end: state.end,
    clusterTreeNodes: state.clusterTreeNodes,
    activeClusterTreeNodeId: state.activeClusterTreeNodeId,
    clusterMethod: state.clusterMethod,
    clusterK: state.clusterK,
    analysisSampleCount: state.analysisSampleCount,
    analysisSampleSeed: state.analysisSampleSeed,
    subnucleosomalThreshold: state.subnucleosomalThreshold,
    accessibilityThreshold: state.accessibilityThreshold,
    datasets: state.datasets,
  })));
  const [reverseView2, setReverseView2] = useState(false);
  const [balanceViews, setBalanceViews] = useState(true);
  // Separate mode: each view's states take the number (colour, place) of View 1's nearest state.
  const [matchLabels, setMatchLabels] = useState(true);
  const [running, setRunning] = useState<ComparisonMode | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [activeMode, setActiveMode] = useState<ComparisonMode | null>(null);
  const [cache, setCache] = useState<Partial<Record<ComparisonMode, CachedResult>>>({});
  const runRef = useRef(0);

  const views = useMemo(() => comparisonViews(panels), [panels]);
  const selected = useMemo(() => {
    const allPeaks = useBrowserStore.getState().getAllPeaks();
    return [...selectedPeaks]
      .map(index => allPeaks.find(peak => peak.index === index))
      .filter((peak): peak is NonNullable<typeof peak> => Boolean(peak))
      .map(peak => ({ start: peak.start, end: peak.end, chrom: peak.chrom, mode: peakModes[peak.index] ?? 'accessibility' }));
    // peakRules/peaksByRule: the peak list getAllPeaks reads.
  }, [selectedPeaks, peakModes, peakRules, peaksByRule]);
  const features = useMemo(() => views.map(view => viewFeatures(view, selected, chrom)), [views, selected, chrom]);
  const pairs = features.length === 2 ? matchedFeaturePairs(features[0], features[1], reverseView2) : [];

  // The reads each comparison panel shows (utils/panelDisplayScope.ts: filter, split, notebook filter, branch, focus,
  // without hidden reads).
  const hiddenReads = useReadActionsStore(s => s.excludedReadIds);
  const splitReads = useSplitPanelStore(s => s.reads);
  const scopeState = useMemo(() => ({ panels, chrom, start, end, filteredReadIds, clusterFocus, clusterAssignments,
    jupyterReadFilter, clusterTreeNodes, activeClusterTreeNodeId }),
  [panels, chrom, start, end, filteredReadIds, clusterFocus, clusterAssignments, jupyterReadFilter, clusterTreeNodes, activeClusterTreeNodeId]);
  const panelScopes = useMemo(() => Object.fromEntries(views.flatMap(view => view.panels.map(panel => [panel.stateKey,
    comparisonPanelScope(scopeState, hiddenReads, panel.stateKey, panel.datasetId)]))),
  // (splitReads: a split's membership is read from its store.)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  [views, scopeState, hiddenReads, splitReads]);
  // The panels' reads a result was computed on (Codex round 3 #11): the scope without the focus' reads, plus the
  // focused cluster ids (applying a result relabels reads, which must not make its own result stale). A cached result
  // on other reads is computed again; a running one is not applied; the shown summary goes when the reads change.
  // (And the read policy: Max gap and the read filters change the reads; Codex round 4 #13.)
  const readPolicy = useBrowserStore(s => readPolicyKeyOf(s as never));
  const scopeKey = useMemo(() => JSON.stringify([readPolicy, Object.fromEntries(views.flatMap(view => view.panels.map(panel => [panel.stateKey, [
    scopeDigest(comparisonPanelScope(scopeState, hiddenReads, panel.stateKey, panel.datasetId, { withFocus: false })),
    [...(clusterFocus[panel.stateKey] ?? [])].sort((a, b) => a - b)]])))]),
  // eslint-disable-next-line react-hooks/exhaustive-deps
  [views, scopeState, hiddenReads, splitReads, clusterFocus, readPolicy]);
  const scopeKeyRef = useRef(scopeKey);
  scopeKeyRef.current = scopeKey;
  // What a result was computed from: when it changes, cached results are stale.
  const definitionKey = JSON.stringify({
    clusterMethod, clusterK, reverseView2, balanceViews, matchLabels, analysisSampleCount, analysisSampleSeed,
    subnucleosomalThreshold, accessibilityThreshold,
    views: views.map((view, index) => ({ chrom: view.chrom, start: view.start, end: view.end,
      // (A panel's strand and lifted haplotype are part of its reads: Codex round 3 #11.)
      keys: view.panels.map(panel => [panel.stateKey, panel.strand ?? null, panel.liftHap ?? null]), features: features[index] })),
  });
  useEffect(() => {
    runRef.current += 1;
    setCache({});
    setActiveMode(null);
    setRunning(null);
  }, [definitionKey]);

  if (views.length !== 2) {
    return (
      <div className="rounded border border-gray-200 bg-gray-50 p-2 text-[11px] text-gray-500 dark:border-white/10 dark:bg-white/5">
        Comparison clustering needs a dataset in each view.
      </div>
    );
  }

  const methodSupported = MATCHED_VIEW_METHODS.has(clusterMethod);
  const countsMatch = features[0].length > 0 && features[0].length === features[1].length;
  const datasetName = (id: string) => datasets.find(dataset => dataset.id === id)?.label ?? id;

  const apply = (response: MatchedClusterResponse, mode: ComparisonMode) => {
    const store = useBrowserStore.getState();
    seedHistoryBaseline(store, 'Before comparison clustering', 'clustering');
    // One fit (joint, or separate with matched numbers): one label space, one cluster order for both views.
    const labelSpace = newLabelSpace('matched-views');
    for (const [stateKey, result] of Object.entries(response.results)) {
      useBrowserStore.getState().setClusterAssignments(stateKey, result.assignments ?? {}, { labelSpace });
    }
    // Matched-domain states are fitted on resampled features, so they are not
    // reassigned as the view moves: they stay as computed until a rerun.
    const after = useBrowserStore.getState();
    after.setClusterPatterns(response.cluster_patterns ?? {});
    after.setClusterCentroids({}, []);
    after.setClusterPeakRegions(features[0].map(feature => ({ ...feature, chrom: views[0].chrom })));
    after.setDynamicClustering(false);
    if (after.activeClusterTreeNodeId) after.syncActiveClusterTreeNode();
    else after.captureActiveClusterTreeNode({ name: 'All reads' });
    useBrowserStore.getState().pushSnapshot(mode === 'joint'
      ? `Co-cluster matched domains (${METHOD_LABELS[clusterMethod] ?? clusterMethod})`
      : `Cluster each view separately (${METHOD_LABELS[clusterMethod] ?? clusterMethod})`);
  };

  const run = async (mode: ComparisonMode) => {
    if (!methodSupported) return;
    if (!countsMatch) {
      setError('Select the same number of peaks in both views: feature 1 of View 1 is matched with feature 1 of View 2, left to right.');
      return;
    }
    let protToken: string | null = null;
    let protProj: string | null = null;
    let protGen: number | null = null;
    if (workspaceHasExistingClustering(useBrowserStore.getState())) {
      const guard = await guardDestructiveActionWithContext({
        reason: 'before_clustering_replace',
        name: 'Before replacing comparison clustering',
        actionLabel: 'replace the current clustering',
        requireExistingClustering: true,
      });
      if (!guard.proceed) return;
      protToken = guard.protectionToken;
      protProj = guard.projectId;
      protGen = guard.workspaceGeneration;
    }
    const runId = ++runRef.current;
    const sentScopeKey = scopeKey;
    setRunning(mode);
    setError(null);
    try {
      const response = await clusterMatchedViews({
        views: views.map((view: ComparisonView, index) => ({
          id: view.id,
          chrom: view.chrom,
          start: view.start,
          end: view.end,
          reverse: index === 1 && reverseView2,
          peak_regions: features[index].map(({ start, end, mode: featureMode }) => ({ start, end, mode: featureMode as PeakMode })),
          panels: view.panels.map(panel => {
            const scope = panelScopes[panel.stateKey] ?? {};
            const { read_ids: rawReadIds, filter_groups: filterGroups, exact_read_ids: exactIds, exclude_read_ids: excludeIds } = scope;
            return {
              dataset_id: panel.datasetId,
              result_key: panel.stateKey,
              ...(!(filterGroups?.length && !exactIds) && rawReadIds !== undefined ? { read_ids: rawReadIds } : {}),
              ...(exactIds ? { exact_read_ids: true } : {}),
              ...(filterGroups?.length ? { filter_groups: filterGroups } : {}),
              ...(excludeIds?.length ? { exclude_read_ids: excludeIds } : {}),
              ...(panel.strand ? { strand: panel.strand } : {}),
              ...(panel.liftHap ? { lift_hap: panel.liftHap } : {}),
            };
          }),
        })),
        mode,
        k: clusterK,
        method: clusterMethod,
        balanceViews,
        matchLabels,
        maxReads: analysisSampleCount ?? undefined,
        sampleSeed: analysisSampleSeed,
        subnucleosomalThreshold,
        accessibilityThreshold,
      }, {
        ...(protToken ? { protectionToken: protToken } : {}),
        ...(protProj ? { expectedProjectId: protProj } : {}),
        ...(protGen !== null ? { expectedGeneration: protGen } : {}),
      });
      if (runId !== runRef.current) return; // the comparison changed while this ran
      if (scopeKeyRef.current !== sentScopeKey) {
        // The panels' reads changed while it ran (a read hidden, a filter): its result is on other reads.
        setError('The panels\u2019 reads changed while this ran; run it again.');
        return;
      }
      const result = { response, summary: summarizeComparison(response, views), scopeKey: sentScopeKey };
      setCache(previous => ({ ...previous, [mode]: result }));
      setActiveMode(mode);
      apply(response, mode);
    } catch (caught) {
      if (runId === runRef.current) setError(caught instanceof Error ? caught.message : 'Clustering failed');
    } finally {
      if (protToken) void releaseProtectionToken(protToken, protProj);
      if (runId === runRef.current) setRunning(null);
    }
  };

  const show = async (mode: ComparisonMode) => {
    const cached = cache[mode];
    // (Computed on reads the panels no longer show, or not yet computed: run it.)
    if (!cached || (cached.scopeKey !== undefined && cached.scopeKey !== scopeKey)) return void run(mode);
    let protToken: string | null = null;
    let protProj: string | null = null;
    if (workspaceHasExistingClustering(useBrowserStore.getState())) {
      const guard = await guardDestructiveActionWithContext({
        reason: 'before_clustering_replace',
        name: 'Before replacing comparison clustering',
        actionLabel: 'replace the current clustering',
        requireExistingClustering: true,
      });
      if (!guard.proceed) return;
      protToken = guard.protectionToken;
      protProj = guard.projectId;
    }
    try {
      apply(cached.response, mode);
      setActiveMode(mode);
    } finally {
      if (protToken) void releaseProtectionToken(protToken, protProj);
    }
  };

  const shownMode = activeMode && cache[activeMode]?.scopeKey === scopeKey ? activeMode : null;
  const active = shownMode ? cache[shownMode] : undefined;
  const methodLabel = METHOD_LABELS[clusterMethod] ?? clusterMethod;
  const kNote = clusterMethod === 'kmeans' || clusterMethod === 'minibatch' ? `, K=${clusterK}` : '';
  const technical = active && active.response.label_space === 'shared'
    && ((active.response.view_separation_nmi ?? 0) > TECHNICAL_SEPARATION_NMI
      || (active.response.dataset_separation_nmi ?? 0) > TECHNICAL_SEPARATION_NMI);

  return (
    <div className="space-y-2 rounded border border-gray-200 bg-white p-2 dark:border-white/10 dark:bg-white/5" data-testid="haplotype-clustering-controls">
      <div>
        <div className="text-xs font-semibold text-gray-800 dark:text-gray-200">Comparison clustering</div>
        <div className="text-[11px] text-gray-500">
          Select peaks in both views (scan or draw them in the comparison panels). Feature 1 of View 1 is matched with feature 1 of View 2, left to right.
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2">
        {views.map((view, index) => (
          <div key={view.id} className="min-w-0 rounded bg-gray-50 p-1.5 dark:bg-black/10">
            <div className="truncate text-[11px] font-semibold text-gray-700 dark:text-gray-300" title={view.panels.map(panel => datasetName(panel.datasetId)).join(', ')}>
              {view.label}: {view.chrom} · {[...new Set(view.panels.map(panel => datasetName(panel.datasetId)))].join(', ')}
            </div>
            <div className="mt-1 space-y-0.5 text-[11px] text-gray-500">
              {features[index].length === 0 ? 'No peaks selected' : features[index].map((feature, featureIndex) => (
                <div key={`${feature.start}-${feature.end}`} className="font-mono">
                  F{index === 1 && reverseView2 ? features[index].length - featureIndex : featureIndex + 1}: {feature.start.toLocaleString()}–{feature.end.toLocaleString()}
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>

      {features[0].length > 0 && features[1].length > 0 && !countsMatch && (
        <div className="rounded bg-amber-50 px-2 py-1 text-[11px] text-amber-800 dark:bg-amber-900/20 dark:text-amber-300">
          {features[0].length} peaks in View 1 and {features[1].length} in View 2: select the same number in both.
        </div>
      )}
      {countsMatch && pairs.some(([a, b]) => Math.abs((a.end - a.start) - (b.end - b.start)) > 0) && (
        <div className="text-[11px] text-gray-500">Matched features differ in width; each is resampled to the same length before clustering.</div>
      )}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-gray-600 dark:text-gray-400">
        <label className="flex items-center gap-1" title="View 2 is inverted relative to View 1: match its features right to left and read each in reverse">
          <input type="checkbox" checked={reverseView2} onChange={event => setReverseView2(event.target.checked)} />
          Reverse View 2
        </label>
        <label className="flex items-center gap-1" title="Fit the states on the same number of reads from every panel, so a deeper view or dataset does not define them alone; every read is then assigned">
          <input type="checkbox" checked={balanceViews} onChange={event => setBalanceViews(event.target.checked)} />
          Balance views
        </label>
        <label className="flex items-center gap-1" title="Cluster each view separately: number each View 2 state after the View 1 state it is nearest to, so the same number, colour and place mean the closest state in both views">
          <input type="checkbox" checked={matchLabels} onChange={event => setMatchLabels(event.target.checked)} data-testid="haplotype-match-labels" />
          Match states
        </label>
      </div>

      <div className="flex flex-wrap gap-1.5">
        <AnalysisButton size="sm" theme="red" variant={activeMode === 'separate' ? 'primary' : 'outline'}
          onClick={() => show('separate')} disabled={running !== null || !methodSupported || !countsMatch}>
          {running === 'separate' ? 'Clustering…' : cache.separate ? 'Show separate result' : 'Cluster each view separately'}
        </AnalysisButton>
        <AnalysisButton size="sm" theme="red" variant={activeMode === 'joint' ? 'primary' : 'outline'}
          onClick={() => show('joint')} disabled={running !== null || !methodSupported || !countsMatch}>
          {running === 'joint' ? 'Co-clustering…' : cache.joint ? 'Show co-clustered result' : 'Co-cluster matched domains'}
        </AnalysisButton>
      </div>
      <div className="text-[11px] text-gray-500">
        {methodSupported
          ? `Method ${methodLabel}${kNote}, from the toolbar's Cluster group.`
          : `The toolbar's clustering method (${methodLabel}) can't be used here: choose Combinatorial, K-means (exact) or K-means (fast).`}
      </div>

      {error && <div className="rounded bg-red-50 px-2 py-1 text-[11px] text-red-700 dark:bg-red-900/20 dark:text-red-300">{error}</div>}

      {active && (
        <div className="space-y-1 overflow-x-auto" data-testid="haplotype-comparison-summary">
          <div className="text-[11px] text-gray-500">
            {active.response.label_space === 'shared'
              ? <>Fitted on {active.response.balanced_fit_reads.toLocaleString()} of {active.response.total_reads.toLocaleString()} reads · view separation (NMI) {fmtNmi(active.response.view_separation_nmi)} · dataset separation {fmtNmi(active.response.dataset_separation_nmi)}</>
              : active.response.label_space === 'per_view_matched'
                ? <>Each view has its own states; a state is numbered as View 1's nearest state (a row pairs matched states). Shares are not a joint fit, so no shift is given.</>
                : <>Each view has its own states (numbered apart); shares can't be compared state by state.</>}
          </div>
          {technical && (
            <div className="rounded bg-amber-50 px-2 py-1 text-[11px] text-amber-800 dark:bg-amber-900/20 dark:text-amber-300">
              The states largely separate the views or datasets. Check for a technical difference (depth, chemistry, quality) before reading this as biology.
            </div>
          )}
          <table className="w-full text-[11px]">
            <thead>
              <tr className="text-left text-gray-500">
                <th className="font-medium">State</th>
                <th className="font-medium">View 1</th>
                <th className="font-medium">View 2</th>
                {active.response.label_space === 'shared' && <th className="font-medium">Shift</th>}
              </tr>
            </thead>
            <tbody>
              {active.summary.map(row => (
                <tr key={row.label} className="border-t border-gray-100 dark:border-white/10">
                  <td className="font-mono">{row.name}</td>
                  <td>{(100 * row.fractions[0]).toFixed(1)}% ({row.counts[0]})</td>
                  <td>{(100 * row.fractions[1]).toFixed(1)}% ({row.counts[1]})</td>
                  {row.shiftPp != null && (
                    <td className={row.shiftPp >= 0 ? 'text-emerald-600' : 'text-rose-600'}>
                      {row.shiftPp >= 0 ? '+' : ''}{row.shiftPp.toFixed(1)} pp
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
