import { assignmentsInScope, type PanelScope } from '../../../utils/panelDisplayScope';
import { keysInOneLabelSpace, mergeChains } from '../../../stores/sharedClusterOrder';
import { sameChrom } from '../../../utils/chromAliases';
import {
  activePanelView,
  panelView,
  viewLocusLabel,
  visibleDatasetPanels,
  type PanelScopeState,
  type PanelView,
} from '../../../utils/panelScope';
import { mainGenomeKey } from '../../../utils/regionNavigation';
import { REFILL_MERGE_REFUSAL, fitAssignments, refillHoldsAssignments, type ClusterRefillInfo } from '../../../features/clusterRefill/clusterRefill';
import { clusterOperationRounds, roundStillCurrent, type ClusterOperationRound } from './clusterOperationRounds';
import type { FirePeak, PeakMode } from '../../../types';
import type { ClusterWindowPeaks } from '../../../types/clustering';
import { getClusterColor } from '../../tracks/read-track/constants';
import type { ClusterSummary } from './OverviewTabContent';

/**
 * The view the Clusters charts plot (fb-n3-clusters, audit H2).
 *
 * V-plots, the projection, enrichment, dissolve and merge read one region's
 * reads. They used the main locus, which goes stale in "Each panel navigates"
 * (and never is a panel on another assembly), so the clustered panel itself
 * was "left out" and the charts were empty. They now plot a panel's own view:
 * the panel the user is working in when it is clustered (panelScope's active
 * panel), else the first clustered panel; the clustered panels showing another
 * view (another locus or reference) are left out, with a note.
 */
export interface ClusterChartScope {
  /** The region (and reference: `genome`, null for the main genome) the charts read. */
  view: PanelView;
  /** The clustered state keys whose panel shows it, in the given order. */
  keys: string[];
  /** Clustered state keys left out (their panels show another view). */
  leftOut: number;
}

const viewId = (v: Pick<PanelView, 'genomeKey' | 'chrom' | 'start' | 'end'>) => `${v.genomeKey}|${v.chrom}:${v.start}-${v.end}`;

export function clusterChartScope(s: PanelScopeState, clusteredKeys: string[], invokedFrom?: string | null): ClusterChartScope {
  const visible = new Set(visibleDatasetPanels(s).map(p => p.id));
  const main: PanelView = {
    chrom: s.chrom, start: s.start, end: s.end, panelId: null, genome: null,
    genomeKey: mainGenomeKey(s), panelIds: [], followsMain: true,
  };
  // Each clustered key's views: its panels' (on screen first); a key without a panel is the main view's.
  const viewsOf = new Map(clusteredKeys.map(key => {
    const panels = s.panels.filter(p => p.contentType === 'dataset' && !!p.datasetId && (p.stateKey ?? p.datasetId) === key);
    panels.sort((a, b) => Number(visible.has(b.id)) - Number(visible.has(a.id)));
    return [key, panels.length ? panels.map(p => panelView(s, p)) : [main]] as const;
  }));
  // invokedFrom: a request made from one panel (the read menu's "here") plots that panel's view.
  const active = activePanelView(s, invokedFrom);
  const shows = (key: string, id: string) => (viewsOf.get(key) ?? []).some(v => viewId(v) === id);
  const firstKey = clusteredKeys[0];
  const view = clusteredKeys.some(key => shows(key, viewId(active)))
    ? active
    : (firstKey ? viewsOf.get(firstKey)![0] : active);
  const id = viewId(view);
  const keys = clusteredKeys.filter(key => shows(key, id));
  return { view, keys, leftOut: clusteredKeys.length - keys.length };
}

/** "1 panel at another locus or on another reference is left out: these plots use chr19:…'s reads." */
export function clusterChartScopeNote(scope: ClusterChartScope, referenceName: (key: string) => string): string | null {
  if (scope.leftOut === 0) return null;
  const n = scope.leftOut;
  const where = `${scope.view.genome ? `${referenceName(scope.view.genome)} ` : ''}${viewLocusLabel(scope.view)}`;
  return `${n} clustered panel${n !== 1 ? 's' : ''} at another locus or on another reference ${n !== 1 ? 'are' : 'is'} left out: `
    + `these plots use the reads at ${where}. Select a panel to plot its clusters.`;
}

/**
 * The clustering's peaks in the plotted view: those on its reference and
 * chromosome (a later run on another panel's reference doesn't lend its peaks).
 * A peak without a recorded reference is matched by its chromosome.
 */
export function clusterChartPeaks<P extends { start: number; end: number; chrom?: string | null; genome?: string | null }>(
  peaks: P[], view: Pick<PanelView, 'chrom' | 'genome'>, mainChrom: string,
): P[] {
  return peaks.filter(p => (p.genome == null || p.genome === (view.genome ?? null))
    && (p.genome != null || !view.genome || p.chrom != null)
    && sameChrom(p.chrom ?? mainChrom, view.chrom));
}

/**
 * Where a request's view is now, for roundStillCurrent: the same panel's
 * current locus (the main locus for a view without a panel). A panel gone or
 * on another reference since gives no locus, so the results are dropped.
 */
export function currentChartView<S extends PanelScopeState & { clusterAssignments: Record<string, Record<string, number> | undefined> }>(
  s: S, sent: Pick<PanelView, 'panelId' | 'genomeKey'>,
): { chrom: string; start: number; end: number; clusterAssignments: S['clusterAssignments'] } {
  const panel = sent.panelId ? s.panels.find(p => p.id === sent.panelId) : undefined;
  if (sent.panelId && !panel) return { chrom: '', start: -1, end: -1, clusterAssignments: s.clusterAssignments };
  const now = panel ? panelView(s, panel) : { chrom: s.chrom, start: s.start, end: s.end, genomeKey: mainGenomeKey(s) };
  if (now.genomeKey !== sent.genomeKey) return { chrom: '', start: -1, end: -1, clusterAssignments: s.clusterAssignments };
  return { chrom: now.chrom, start: now.start, end: now.end, clusterAssignments: s.clusterAssignments };
}

/**
 * Whether a dissolve/merge round may still be applied: every panel it covered
 * still shows the view it was sent for (not only the plotted one), and their
 * assignments are the ones sent (roundStillCurrent).
 */
export function chartRoundStillCurrent<S extends PanelScopeState & { clusterAssignments: Record<string, Record<string, number> | undefined> }>(
  round: ClusterOperationRound, sent: PanelView, s: S,
): boolean {
  if (!roundStillCurrent(round, sent, currentChartView(s, sent))) return false;
  // A refill pass's labels live meanwhile on a panel of this round: the answer would be stored as the fit (3.1.4
  // merge Codex #4). Only the round's own panels: a refill landing on another panel meanwhile does not drop an
  // answer the server has already stored (3.1.5 integration audit #1).
  const keys = new Set(Object.values(round.keyByDataset));
  const info = (s as unknown as { clusterRefillInfo?: Record<string, ClusterRefillInfo> }).clusterRefillInfo ?? {};
  if (refillHoldsAssignments({ clusterRefillInfo: Object.fromEntries(Object.entries(info).filter(([k]) => keys.has(k))),
    clusterAssignments: s.clusterAssignments as Record<string, Record<string, number>> })) return false;
  const id = viewId(sent);
  return Object.values(round.keyByDataset).every(key => {
    const panels = s.panels.filter(p => p.contentType === 'dataset' && !!p.datasetId && (p.stateKey ?? p.datasetId) === key);
    if (panels.length === 0) return sent.followsMain && viewId({ genomeKey: mainGenomeKey(s), chrom: s.chrom, start: s.start, end: s.end }) === id;
    return panels.some(p => viewId(panelView(s, p)) === id);
  });
}

const regionsSignature = (regions: unknown) => JSON.stringify(Array.isArray(regions)
  ? regions.map((r: { start: number; end: number; mode?: string; chrom?: string | null; genome?: string | null }) =>
    [r.start, r.end, r.mode ?? 'accessibility', r.chrom ?? null, r.genome ?? null])
  : null);

/**
 * The peaks the plotted panels were clustered on: their own matched peaks when
 * the run went over panels at several loci (and that run's peaks are still the
 * clustering's), else the clustering's peaks on the view's reference and chromosome.
 */
export function clusterChartRunPeaks<P extends { start: number; end: number; mode?: string; chrom?: string | null; genome?: string | null }>(
  regions: P[],
  windowPeaks: {
    regions: unknown;
    byKey: Record<string, Array<{ start: number; end: number; mode?: string }>>;
    views?: Record<string, { chrom: string; genome: string | null }>;
  } | null,
  keys: string[], view: Pick<PanelView, 'chrom' | 'genome' | 'start' | 'end'>, mainChrom: string,
): Array<{ start: number; end: number; mode?: string }> {
  // The same peaks as that run (a branch, snapshot, saved clustering or
  // reopened session restores a copy of them), clustered on the plotted view's
  // reference and chromosome, and the panel's own peaks are in the plotted view.
  if (windowPeaks && regionsSignature(windowPeaks.regions) === regionsSignature(regions)) {
    const key = keys.find(k => windowPeaks.byKey[k]
      && (!windowPeaks.views?.[k] || ((windowPeaks.views[k].genome ?? null) === (view.genome ?? null)
        && sameChrom(windowPeaks.views[k].chrom, view.chrom))));
    const own = key ? windowPeaks.byKey[key] : undefined;
    if (own?.some(p => p.start < view.end && p.end > view.start)) return own;
  }
  return clusterChartPeaks(regions, view, mainChrom);
}

/** What the merge inputs read from the store (BrowserState has it all). */
export type ClusterMergeState = PanelScopeState & {
  clusterAssignments: Record<string, Record<string, number> | undefined>;
  clusterPeakRegions: Array<{ start: number; end: number; mode?: string; chrom?: string | null; genome?: string | null }>;
  clusterWindowPeaks: ClusterWindowPeaks | null;
  selectedPeaks: Set<number>;
  peakModes: Record<number, string | undefined>;
  getAllPeaks: () => FirePeak[];
  clusterRefillInfo?: Record<string, ClusterRefillInfo>;
};

/**
 * The peaks Merge similar clusters, Delete and the read map compare the
 * clusters on, for one view: the clustering's (its run's peaks in that view,
 * see clusterChartRunPeaks), else the selected peaks in that view; none: the
 * server's stored peaks. The map's preview and every merge use this list, so
 * the preview is what Merge does.
 */
export function clusterMergePeaks(
  s: Pick<ClusterMergeState, 'chrom' | 'clusterPeakRegions' | 'clusterWindowPeaks' | 'selectedPeaks' | 'peakModes' | 'getAllPeaks'>,
  keys: string[],
  view: Pick<PanelView, 'chrom' | 'genome' | 'start' | 'end'>,
): Array<{ start: number; end: number; mode: PeakMode }> {
  if (s.clusterPeakRegions.length > 0) {
    return clusterChartRunPeaks(s.clusterPeakRegions, s.clusterWindowPeaks, keys, view, s.chrom)
      .map(p => ({ start: p.start, end: p.end, mode: (p.mode || 'accessibility') as PeakMode }));
  }
  const allPeaks = s.getAllPeaks();
  const selected = Array.from(s.selectedPeaks)
    .map(idx => allPeaks.find(p => p.index === idx))
    .filter((p): p is FirePeak => p !== undefined);
  return clusterChartPeaks(selected, view, s.chrom)
    .map(p => ({ start: p.start, end: p.end, mode: (s.peakModes[p.index] || 'accessibility') as PeakMode }));
}

/**
 * Everything a merge (Merge similar clusters, Delete) sends, whichever button
 * or Copilot action runs it (fb-n6-integ): the clustered panels showing the
 * charts' view (clusterChartScope; the others are left out and counted), that
 * view's locus and reference (`view.genome` is the request's panel_genome),
 * its peaks (clusterMergePeaks), and the rounds to send (one panel per dataset
 * per request). Apply a round's answer only while chartRoundStillCurrent.
 */
export interface ClusterMergeInputs extends ClusterChartScope {
  peakRegions: Array<{ start: number; end: number; mode: PeakMode }>;
  rounds: ClusterOperationRound[];
  /** Why nothing is sent (a refill pass holds the labels: REFILL_MERGE_REFUSAL), else null. */
  refused: string | null;
}

export function clusterMergeInputs(
  s: ClusterMergeState,
  clusteredKeys: string[],
  stateKeyToDs: Record<string, string>,
): ClusterMergeInputs {
  // One fit's panels (Codex round 3 #10): another fit's C0 is another pattern; it is never pooled into this merge.
  const oneFit = keysInOneLabelSpace(s as Parameters<typeof keysInOneLabelSpace>[0], clusteredKeys);
  const scope = clusterChartScope(s, oneFit);
  // Every merge and Delete (buttons and Copilot) is refused while a refill pass's labels are live: they would be
  // merged and stored as the fit's (3.1.4 merge Codex #4; the manual merge's guard, final audit #3).
  const refused = refillHoldsAssignments(s as unknown as Parameters<typeof refillHoldsAssignments>[0]) ? REFILL_MERGE_REFUSAL : null;
  const fitted = fitAssignments(
    s.clusterAssignments as Record<string, Record<string, number>>,
    (s as unknown as { clusterRefillInfo?: Record<string, ClusterRefillInfo> }).clusterRefillInfo,
    (s as unknown as { clusterDynamicAdded?: Record<string, Record<string, number>> }).clusterDynamicAdded,
  );
  return {
    ...scope,
    peakRegions: clusterMergePeaks(s, scope.keys, scope.view),
    rounds: refused ? [] : clusterOperationRounds(scope.keys, stateKeyToDs, s.clusterAssignments, fitted),
    refused,
  };
}

/**
 * The clusters of some panels (fb-n6-integ): each cluster with its read count
 * per panel (in `keys` order), in the first panel's cluster order; the focus
 * and the picked clusters of those panels. The read map, the V-plots and
 * Differences each read their own panels' (a panel they leave out, at another
 * locus or on another reference, is neither shown nor changed by them).
 */
export interface ScopedClusters {
  clusters: ClusterSummary[];
  /** The focused clusters (the first panel's; null: all shown). */
  focus: Set<number> | null;
  /** `clusters` within the focus. */
  visible: ClusterSummary[];
  /** The clusters picked in any of the panels. */
  selected: Set<number>;
}

export function scopedClusters(
  keys: string[],
  s: {
    clusterAssignments: Record<string, Record<string, number> | undefined>;
    clusterOrder: Record<string, number[] | undefined>;
    clusterFocus: Record<string, Set<number> | null | undefined>;
    selectedClusters: Record<string, Set<number> | undefined>;
  },
  /** Each panel's displayed reads without its focus (utils/panelDisplayScope.ts; absent: every assigned read). */
  scopes?: Record<string, PanelScope>,
): ScopedClusters {
  // Counts of the reads each panel shows (Codex round 3 #10): hidden, filtered or split-away reads are not counted.
  const countsPerKey = keys.map(key => {
    const counts = new Map<number, number>();
    const shown = scopes?.[key] ? assignmentsInScope(s.clusterAssignments[key], scopes[key]) : s.clusterAssignments[key] ?? {};
    for (const cluster of Object.values(shown)) counts.set(cluster, (counts.get(cluster) || 0) + 1);
    return counts;
  });
  const all = new Set<number>();
  for (const counts of countsPerKey) for (const cluster of counts.keys()) all.add(cluster);
  // Every panel's order (a cluster only a later panel has takes the place it gives it), then the rest by number.
  const merged = mergeChains(keys.map(key => s.clusterOrder[key] ?? []));
  const order = [
    ...merged.filter(cluster => all.has(cluster)),
    ...[...all].filter(cluster => !merged.includes(cluster)).sort((a, b) => a - b),
  ];
  const clusters = order.map(cluster => {
    const counts = countsPerKey.map(c => c.get(cluster) || 0);
    return { cluster, color: getClusterColor(cluster), counts, totalCount: counts.reduce((a, b) => a + b, 0) };
  });
  // Each panel's own focus: a cluster is shown when some panel shows it (a panel without a focus shows all of its).
  const focusSets = keys.map(key => s.clusterFocus[key]);
  const focus = keys.length && focusSets.every(f => f?.size) ? new Set(focusSets.flatMap(f => [...f!])) : null;
  const selected = new Set<number>();
  for (const key of keys) for (const cluster of s.selectedClusters[key] ?? []) selected.add(cluster);
  return {
    clusters,
    focus,
    visible: focus ? clusters.filter(cd => focus.has(cd.cluster)) : clusters,
    selected,
  };
}
