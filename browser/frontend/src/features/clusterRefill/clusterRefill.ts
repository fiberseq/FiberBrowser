/**
 * Cluster refill (3.1.4). A clustering fits some reads: the displayed reads while its full refinement runs (and
 * when that refinement is stopped, e.g. by hiding a cluster), or a capped / sampled cohort. Hiding clusters then
 * left only the fitted members of the visible clusters to draw. With refill on, as soon as any cluster is hidden
 * every read of the panel's working set is assigned to the stored fit (its centroids or patterns: the same
 * /api/assign_to_clusters pass dynamic reassignment uses, with the read filters of the read track), so the display
 * samples the visible clusters' members from the whole working set, up to the display limit. Reads farther than
 * `clusterRefillMaxDistance` from every cluster stay Unassigned. A read the fit labelled keeps its label.
 *
 * Nothing runs while no cluster is hidden; one pass per (fit, view, read filters, settings): hiding or showing other
 * clusters afterwards reuses it.
 *
 * While a pass is current the panel's assignments are exactly its working set's final labels, so the cluster list,
 * Read Stats and the charts count the working set under the current read filters. The assignments from before the
 * first pass (`base`) are kept: a later pass (another view, filter or cutoff) starts again from them, and turning the
 * refill off restores them. When anything else rewrites the assignments (a new fit, a merge), those become the base.
 */
import { getClusterLabel, UNASSIGNED_CLUSTER_ID } from '../../components/tracks/read-track/constants';

/** services/dynamic_clustering.DEFAULT_REFILL_MAX_DISTANCE. */
export const DEFAULT_CLUSTER_REFILL_MAX_DISTANCE = 0.5;

export interface ClusterRefillInfo {
  /** The pass's identity (refillRequestKey). */
  requestKey: string;
  /** Reads in the panel's working set (after the read filters), Unassigned included. */
  total: number;
  /** Each cluster's reads in that working set (final labels: a fitted read keeps its fit label). */
  counts: Record<string, number>;
  /** Reads the pass labelled (not in the fit). */
  added: number;
  /** The assignments before the refill (the fit's), restored when the refill is turned off. */
  base?: Record<string, number>;
  /** The assignments map the pass wrote (identity: whether anything rewrote them since). */
  written?: Record<string, number>;
  /** The panel's label space when the pass ran (the fit's), restored with `base`. */
  labelSpace?: string;
  /** Quality-filter key captured when this refill was hydrated from a saved session/checkpoint. */
  restoredQualityKey?: string;
}

/** The fit's assignments for a new pass: the kept base while the assignments are still the refill's own, else the
 * current assignments (a new fit or edit since). */
export function refillBase(info: ClusterRefillInfo | undefined, current: Record<string, number> | undefined): Record<string, number> {
  if (info?.base && info.written && info.written === current) return info.base;
  return current ?? {};
}

function stripQualityRevision(requestKey: string): string {
  const idx = requestKey.lastIndexOf('|q');
  return idx >= 0 ? requestKey.slice(0, idx) : requestKey;
}

/** Whether a panel's last pass is current: same identity, and its assignments are still the ones it wrote (an undo,
 * a new fit or a merge since asks for a new pass). A restored refill stays current across an identical quality-filter
 * revision confirmation (`restoredQualityKey`). */
export function refillIsCurrent(info: ClusterRefillInfo | undefined, requestKey: string | null,
  current: Record<string, number> | undefined, currentQualityKey?: string): boolean {
  if (!info || requestKey == null) return false;
  if (info.written !== undefined && info.written !== current) return false;
  if (info.requestKey === requestKey) return true;
  if (
    info.restoredQualityKey !== undefined
    && currentQualityKey !== undefined
    && info.restoredQualityKey === currentQualityKey
    && stripQualityRevision(info.requestKey) === stripQualityRevision(requestKey)
  ) {
    return true;
  }
  return false;
}

const dynamicAddedOwner = new WeakMap<Record<string, number>, Record<string, number>>();

/** Bind a dynamic-projection delta map to the exact live assignments map that produced it. */
export function bindDynamicAddedOwner(
  dyn: Record<string, number>,
  writtenAssignments: Record<string, number>,
): void {
  dynamicAddedOwner.set(dyn, writtenAssignments);
}

/** Return ``dynamicAdded`` only when it still belongs to ``current`` (unbound test maps pass through). */
export function activeDynamicAdded(
  current: Record<string, number> | undefined,
  dynamicAdded: Record<string, number> | undefined,
): Record<string, number> | undefined {
  if (!dynamicAdded || !current) return undefined;
  const owner = dynamicAddedOwner.get(dynamicAdded);
  if (owner !== undefined && owner !== current) return undefined;
  return dynamicAdded;
}

/** Strip transient dynamic pan additions from a panel's live assignments so only immutable fitted labels remain. */
export function fittedOnlyAssignments(
  current: Record<string, number> | undefined,
  dynamicAdded: Record<string, number> | undefined,
): Record<string, number> {
  const out: Record<string, number> = Object.create(null);
  if (!current) return out;
  const activeDyn = activeDynamicAdded(current, dynamicAdded);
  for (const [id, label] of Object.entries(current)) {
    if (activeDyn && Object.prototype.hasOwnProperty.call(activeDyn, id) && activeDyn[id] === label) {
      continue;
    }
    out[id] = label;
  }
  return out;
}

/** The assignments a session or snapshot keeps: the fit's own (`base`) where a pass's labels are live (a reload runs
 * the pass again), with transient dynamic pan projections stripped so saved state keeps immutable fitted labels. */
export function fitAssignments(
  assignments: Record<string, Record<string, number>>,
  info: Record<string, ClusterRefillInfo> | undefined,
  dynamicAdded?: Record<string, Record<string, number>> | undefined,
): Record<string, Record<string, number>> {
  let out = assignments;
  const allKeys = new Set([...Object.keys(info ?? {}), ...Object.keys(dynamicAdded ?? {})]);
  for (const key of allKeys) {
    const i = info?.[key];
    const base = (i?.base && i.written && i.written === assignments[key]) ? i.base : assignments[key];
    if (!base) continue;
    const dyn = activeDynamicAdded(base, dynamicAdded?.[key]);
    const stripped = dyn && Object.keys(dyn).length > 0 ? fittedOnlyAssignments(base, dyn) : base;
    if (stripped !== assignments[key]) {
      if (out === assignments) out = { ...assignments };
      out[key] = stripped;
    }
  }
  return out;
}

/** Whether a refill pass's labels are live in some panel (its assignments are still the ones the pass wrote). */
export function refillHoldsAssignments(s: { clusterRefillInfo?: Record<string, ClusterRefillInfo>;
  clusterAssignments: Record<string, Record<string, number>> }): boolean {
  return Object.entries(s.clusterRefillInfo ?? {}).some(([key, i]) => !!i?.written && i.written === s.clusterAssignments[key]);
}

/** A merge while a refill holds the labels would merge the pass's labels, not the fit's (final audit #3): refused. */
export const REFILL_MERGE_REFUSAL = 'Merging is off while clusters are hidden and Fill from all reads is on: show all clusters or turn Fill from all reads off, then merge.';

export function clampRefillDistance(value: unknown): number {
  const n = Number(value);
  if (!Number.isFinite(n)) return DEFAULT_CLUSTER_REFILL_MAX_DISTANCE;
  return Math.max(0, Math.min(1, n));
}

const fitIds = new WeakMap<object, number>();
let nextFitId = 1;
/** A stable id per stored model object (a new fit stores new objects). */
export function fitIdentity(model: object | null | undefined): number {
  if (!model) return 0;
  let id = fitIds.get(model);
  if (id === undefined) { id = nextFitId++; fitIds.set(model, id); }
  return id;
}

/** Whether a panel's focus hides any cluster (a focus set naming some clusters). */
export function hidesClusters(focus: Set<number> | null | undefined): boolean {
  return focus != null && focus.size > 0;
}

/**
 * The refill's merge over the fit's assignments (`base`): each working-set read's final label (the fit's when it
 * has one, else the pass's), the reads the fit didn't label, and each cluster's reads over the whole working set.
 */
export function mergeRefill(
  base: Record<string, number> | undefined,
  returned: Record<string, number>,
): { final: Record<string, number>; added: Record<string, number>; counts: Record<string, number>; total: number } {
  const have = base ?? {};
  // Exactly the working set's labels while the pass is current (counts follow the read filters); the fit's own map
  // (`base`) comes back once no cluster is hidden (useClusterRefill staleRefills) or the refill is turned off.
  // Use null-prototype dictionaries so valid read IDs like "__proto__" or "constructor" are stored safely (Round 18 M5).
  const final: Record<string, number> = Object.create(null);
  const added: Record<string, number> = Object.create(null);
  const counts: Record<string, number> = Object.create(null);
  let total = 0;
  for (const [id, cluster] of Object.entries(returned)) {
    const fitted = Object.prototype.hasOwnProperty.call(have, id);
    const label = fitted ? have[id] : cluster;
    if (!fitted) added[id] = cluster;
    final[id] = label;
    counts[String(label)] = (counts[String(label)] ?? 0) + 1;
    total += 1;
  }
  return { final, added, counts, total };
}

/** "Cluster 3", "Clusters 1, 3" (in the given order; Unassigned by name). */
export function visibleClustersLabel(clusters: number[]): string {
  if (clusters.length === 1) return getClusterLabel(clusters[0], true) === `C${clusters[0]}` ? `Cluster ${clusters[0]}` : getClusterLabel(clusters[0], true);
  return `Clusters ${clusters.map(c => (c === UNASSIGNED_CLUSTER_ID ? 'Unassigned' : String(c))).join(', ')}`;
}

/**
 * The panel's line for a refilled display: "Cluster 3: 1,840 of 24,112 reads (all shown)" or
 * "Clusters 1, 3: showing 2,000 of 5,310 (24,112 reads)". Counts are the whole working set's, never the display's.
 */
export function refillStatusText(info: ClusterRefillInfo, visible: number[], displayed: number): string {
  const members = visible.reduce((n, c) => n + (info.counts[String(c)] ?? 0), 0);
  const label = visibleClustersLabel(visible);
  const fmt = (n: number) => n.toLocaleString('en-US');
  if (displayed >= members) return `${label}: ${fmt(members)} of ${fmt(info.total)} reads (all shown)`;
  return `${label}: showing ${fmt(displayed)} of ${fmt(members)} (${fmt(info.total)} reads)`;
}
