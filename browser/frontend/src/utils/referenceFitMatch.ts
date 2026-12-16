/**
 * Per-panel clustering matched to a shared reference (the shared cluster order, stores/sharedClusterOrder.ts): a
 * Cluster run over some panels while other displayed panels still show the model's fit on the same features takes
 * that fit's numbers, so cluster 1 is the same pattern in every panel. The server matches (ClusterAllRequest.reference:
 * each new cluster takes the number of the reference centroid nearest it, one-to-one; a cluster with no counterpart a
 * new number) and stores the matched numbers under the reference's fit id, so Python renders and sorts see the
 * numbers the browser shows. With per-panel order (clusterOrderScope 'per-panel') a run keeps its own numbers.
 *
 * Invariants (Codex round 2):
 * - The reference is the model's own fit: its label space, centroids and the features it was fitted on
 *   (fitSignature) are one record, saved and restored together; a fit on other features is never matched to it.
 * - A matched fit never replaces the reference's centroids: clusters it adds join the model (modelAfterMatch), so a
 *   later fit can still be matched to every reference cluster.
 * - Only displayed panels make a reference (a state key left behind by a duplicated panel does not).
 */

type Centroids = Record<number, number[]>;

interface ReferenceState {
  clusterOrderScope?: 'shared' | 'per-panel';
  clusterModelLabelSpace?: string | null;
  clusterModelSignature?: string | null;
  clusterModelFitKeys?: string[] | null;
  clusterCentroids?: Centroids;
  clusterAssignments: Record<string, Record<string, number>>;
  clusterLabelSpace?: Record<string, string>;
  panels?: Array<{ contentType?: string; stateKey?: string | null; datasetId?: string | null; collapsed?: boolean }>;
}

/** The reference a fit is matched to (ClusterAllRequest.reference). */
export interface ClusterReferencePayload {
  label_space: string;
  centroids: Centroids;
  next_id: number;
}

/**
 * The features a fit is computed from: the locus' chromosome and reference, the peaks with their modes, the feature
 * rules (their content, not only their ids), the method and the feature thresholds. Two fits are comparable only when
 * these are equal.
 */
export function fitSignature(f: {
  chrom: string; genome?: string | null; peaks: Array<{ start: number; end: number; mode?: string; chrom?: string }>;
  rules?: unknown[]; method: string; subnucleosomalThreshold?: number; accessibilityThreshold?: number;
  /** Panels' own windows (whole view, other loci): their features, whichever panels ran (Codex round 3 #3). */
  windows?: Array<{ chrom?: string; peaks: Array<{ start: number; end: number; mode?: string }> }> | null;
}): string {
  const chromKey = (c?: string) => (c ?? f.chrom).replace(/^chr/i, '').toLowerCase();
  const windows = f.windows ? [...new Set(f.windows.map(w => JSON.stringify([chromKey(w.chrom),
    w.peaks.map(p => [p.start, p.end, p.mode ?? 'accessibility'])])))].sort() : null;
  return JSON.stringify({
    chrom: chromKey(),
    genome: f.genome ?? null,
    peaks: f.peaks.map(p => [chromKey(p.chrom), p.start, p.end, p.mode ?? 'accessibility']),
    windows,
    rules: f.rules ?? [],
    method: f.method,
    sub: f.subnucleosomalThreshold ?? null,
    acc: f.accessibilityThreshold ?? null,
  });
}

/**
 * The reference for a Cluster run over `runKeys` (null: none): other displayed panels show the model's fit, the
 * model has centroids, and this run's features are the model's (signature).
 */
export function referenceForRun(state: ReferenceState, runKeys: string[], signature: string): ClusterReferencePayload | null {
  if ((state.clusterOrderScope ?? 'shared') !== 'shared') return null;
  const space = state.clusterModelLabelSpace;
  const ref = state.clusterCentroids ?? {};
  if (!space || !Object.keys(ref).length || !state.clusterModelSignature || state.clusterModelSignature !== signature) return null;
  const run = new Set(runKeys);
  const shown = new Set((state.panels ?? []).filter(p => (p.contentType ?? 'dataset') === 'dataset' && !p.collapsed)
    .map(p => p.stateKey ?? p.datasetId).filter((k): k is string => !!k));
  const others = [...shown].filter(k => !run.has(k)
    && Object.keys(state.clusterAssignments[k] ?? {}).length > 0 && state.clusterLabelSpace?.[k] === space);
  if (!others.length) return null;
  // (New clusters numbered after the fit's own: another fit's numbers are not this fit's.)
  let next = Math.max(...Object.keys(ref).map(Number));
  for (const [k, a] of Object.entries(state.clusterAssignments)) {
    if (state.clusterLabelSpace?.[k] !== space) continue;
    for (const c of Object.values(a ?? {})) if (c > next) next = c;
  }
  return { label_space: space, centroids: { ...ref }, next_id: next + 1 };
}

/**
 * The model after a matched fit: the fit's own centroids for the clusters it has (its panels are reassigned with
 * them on a pan; Codex round 3 #4), the reference's for clusters it lacks (a later fit can still be matched to every
 * reference cluster; round 2 #1).
 */
export function modelAfterMatch(reference: Centroids, matched: Centroids | undefined): Centroids {
  return { ...reference, ...(matched ?? {}) };
}
