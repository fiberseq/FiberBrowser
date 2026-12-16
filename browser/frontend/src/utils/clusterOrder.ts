/**
 * The cluster order after navigation reassigns reads to existing clusters.
 * Clusters keep the order they had (from clustering, or as the user arranged
 * them); clusters not in it yet (e.g. the unassigned group) go after them,
 * largest first. With no order yet, largest first. Null when nothing changes.
 */
export function mergeClusterOrder(current: number[] | undefined, counts: Array<[number, number]>): number[] | null {
  const bySize = [...counts].sort(([, a], [, b]) => b - a).map(([id]) => id);
  if (!current || current.length === 0) return bySize.length > 0 ? bySize : null;
  const known = new Set(current);
  const added = bySize.filter(id => !known.has(id));
  return added.length > 0 ? [...current, ...added] : null;
}

/** One sort response's answer for one panel (/api/sort_reads results[dataset]). */
export interface SortClusterResult {
  cluster_order?: number[];
  /** Per cluster: the metric's sum and the number of reads with a value (metric and value sorts). */
  cluster_stats?: Record<string, { sum: number; n: number }>;
}

/**
 * One cluster order for a sort that ran as several requests (split panels, a dataset shown twice, panels at other
 * loci, unlinked panels): the clusters' means pooled over every panel's sorted reads when every answer carries its
 * per-cluster sums (metric and value sorts), clusters without a value last; else (similarity, projection) the first
 * answer with two or more clusters, then clusters only the others hold. Null when no answer orders clusters.
 * Ties keep the order the clusters first appear in the answers.
 */
export function pooledClusterOrder(results: SortClusterResult[], descending: boolean): number[] | null {
  const withOrder = results.filter(r => r.cluster_order?.length);
  if (!withOrder.length) return null;
  const seen: number[] = [];
  for (const r of withOrder) for (const c of r.cluster_order!) if (!seen.includes(c)) seen.push(c);
  if (withOrder.every(r => r.cluster_stats)) {
    const sum = new Map<number, number>();
    const n = new Map<number, number>();
    for (const r of withOrder) for (const [key, st] of Object.entries(r.cluster_stats!)) {
      const c = Number(key);
      sum.set(c, (sum.get(c) ?? 0) + (Number(st.sum) || 0));
      n.set(c, (n.get(c) ?? 0) + (Number(st.n) || 0));
      if (!seen.includes(c)) seen.push(c);
    }
    const rank = new Map(seen.map((c, i) => [c, i]));
    const valued = seen.filter(c => (n.get(c) ?? 0) > 0);
    const mean = (c: number) => sum.get(c)! / n.get(c)!;
    valued.sort((a, b) => (descending ? mean(b) - mean(a) : mean(a) - mean(b)) || rank.get(a)! - rank.get(b)!);
    return [...valued, ...seen.filter(c => !valued.includes(c))];
  }
  const reference = withOrder.find(r => r.cluster_order!.length > 1) ?? withOrder[0];
  const out = [...reference.cluster_order!];
  for (const c of seen) if (!out.includes(c)) out.push(c);
  return out;
}

/**
 * Whether pooled answers order clusters by a real difference: the pooled means of two clusters differ (metric and
 * value sorts), or (similarity, projection) an answer orders two or more clusters. A pool whose every value ties is not.
 */
export function pooledClusterOrderInformative(results: SortClusterResult[]): boolean {
  const withOrder = results.filter(r => r.cluster_order?.length);
  if (!withOrder.length) return false;
  if (!withOrder.every(r => r.cluster_stats)) return withOrder.some(r => r.cluster_order!.length > 1);
  const sum = new Map<number, number>();
  const n = new Map<number, number>();
  for (const r of withOrder) for (const [key, st] of Object.entries(r.cluster_stats!)) {
    const c = Number(key);
    sum.set(c, (sum.get(c) ?? 0) + (Number(st.sum) || 0));
    n.set(c, (n.get(c) ?? 0) + (Number(st.n) || 0));
  }
  const means = [...n.keys()].filter(c => n.get(c)! > 0).map(c => sum.get(c)! / n.get(c)!);
  return means.length > 1 && means.some(m => Math.abs(m - means[0]) > 1e-12);
}

/**
 * pooledClusterOrder per label space: answers for panels of one fit pool into one order; panels fitted separately
 * are not pooled together by cluster number. `spaceOf` names a panel's space (null: its own, e.g. an SV split).
 */
export function pooledClusterOrders<T extends { stateKey: string; result: SortClusterResult }>(
  answers: T[], descending: boolean, spaceOf: (stateKey: string) => string | null,
): Map<string, number[]> {
  const groups = new Map<string, SortClusterResult[]>();
  for (const { stateKey, result } of answers) {
    const space = spaceOf(stateKey) ?? `own:${stateKey}`;
    groups.set(space, [...(groups.get(space) ?? []), result]);
  }
  const out = new Map<string, number[]>();
  for (const [space, results] of groups) {
    const order = pooledClusterOrder(results, descending);
    if (order) out.set(space, order);
  }
  return out;
}

/** Whether these panels' clusters are one fit's (a sort request may pool them by cluster number). */
export function oneLabelSpace(keys: string[], spaceOf: (stateKey: string) => string | null, clustered: (stateKey: string) => boolean): boolean {
  const spaces = new Set(keys.filter(clustered).map(k => spaceOf(k) ?? `own:${k}`));
  return spaces.size <= 1;
}
