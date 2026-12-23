/**
 * Pure cluster pop-out membership, linked/unlinked source panel resolution, naming,
 * outside-fitted-region checks, and canonical SHA-256 membership digest (3.2).
 *
 * Semantics (3.2):
 * - Linked panels (co-clustered, one label space): popping cluster N pops it out of EACH
 *   linked dataset as separate datasets ("WT · Cluster 3", "KO · Cluster 3"), never pooled.
 * - Unlinked panels: only the selected/invoked panel's dataset.
 * - Membership default = 'follow' (option 'freeze'), 'current' includes refilled reads (option 'fit').
 * - Outside the fitted region: frozen molecules only + "Outside the fitted region · Go back"; never parent reads.
 */
import type { BrowserState } from '../../stores/browserStore';
import type { Dataset, ReadPoolDescriptor, ReadPoolOrigin } from '../../types/dataset';
import type { PanelConfig } from '../../types';
import { getClusterColor, getClusterLabel, UNASSIGNED_CLUSTER_ID } from '../../components/tracks/read-track/constants';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import { sameChrom } from '../../utils/chromAliases';
import { DEFAULT_LABEL_SPACE } from '../../stores/sharedClusterOrder';
import {
  assignmentsInScope,
  panelDisplayScope,
  type DisplayScopeState,
  type HiddenReads,
  type PanelScope,
} from '../../utils/panelDisplayScope';
import { refillBase, refillIsCurrent } from '../clusterRefill/clusterRefill';
import {
  getCachedPopoutRefill,
  isPopoutRefillInflight,
  popoutRefillRequestKey,
  refillRequestKey,
} from '../clusterRefill/useClusterRefill';
import { activeClusterRefinement } from '../../utils/progressiveAnalysis';
import { isMetaChrom } from '../metaLocus/metaChrom';

export const MAX_POPOUT_DATASETS = 8;
export const MAX_POPOUT_MEMBERS = 500_000;

export type PopOutMode = 'follow' | 'freeze';
export type PopOutMembership = 'current' | 'fit';
export type PopOutCombine = 'union' | 'separate';

export interface ClusterCountSummary {
  clusterId: number;
  label: string;
  color: string;
  totalCount: number;
  fitCount: number;
  refillCount: number;
}

export interface PanelClusterMembership {
  panel: PanelConfig;
  dataset: Dataset;
  stateKey: string;
  origin: ReadPoolOrigin;
  scope: PanelScope;
  currentAssignments: Record<string, number>;
  fitAssignments: Record<string, number>;
  clusters: ClusterCountSummary[];
  hasRefill: boolean;
  isRefillStale: boolean;
  isSampledWithoutRefill: boolean;
  isPreviewFit: boolean;
  isRefinementRunning: boolean;
  isRefillLoading: boolean;
  canRunRefill: boolean;
  previewDisplayedCount: number;
  unsupportedReason: string | null;
}

/** Canonical sorted deduplicated member read IDs (identical to backend read_pools.canonical_members). */
export function canonicalMembers(ids: Iterable<string>): string[] {
  const unique = new Set<string>();
  for (const id of ids) if (id) unique.add(String(id));
  return [...unique].sort();
}

/** Pure SHA-256 hex digest (UTF-8) over `canonicalMembers(ids).join('\n')`, matching Python hashlib.sha256. */
export function membershipDigest(ids: Iterable<string>): string {
  const bytes = new TextEncoder().encode(canonicalMembers(ids).join('\n'));
  return sha256Hex(bytes);
}

// Minimal pure-JS FIPS 180-4 SHA-256 so digest parity works synchronously in both browser and Node/Vitest.
const K256 = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function sha256Hex(data: Uint8Array): string {
  const bitLenHi = Math.floor((data.length * 8) / 0x100000000);
  const bitLenLo = (data.length * 8) >>> 0;
  const paddedLen = Math.ceil((data.length + 9) / 64) * 64;
  const buf = new Uint8Array(paddedLen);
  buf.set(data);
  buf[data.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(paddedLen - 8, bitLenHi, false);
  view.setUint32(paddedLen - 4, bitLenLo, false);

  let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
  let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;
  const w = new Uint32Array(64);
  const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));

  for (let off = 0; off < paddedLen; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + K256[i] + w[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7].map(x => x.toString(16).padStart(8, '0')).join('');
}

/** Whether a dataset/panel can be popped out (explicit refusals for unsupported kinds). */
export function popoutUnsupportedReason(
  dataset: Dataset | undefined,
  panel: PanelConfig | undefined,
  originChrom: string,
): string | null {
  if (!dataset || !panel) return 'Dataset panel not found.';
  if (isMetaChrom(originChrom)) return 'Meta-locus virtual views cannot be popped out as cluster datasets yet.';
  if (dataset.data_type === 'bam_livelift' || panel.liftHap) {
    return `${dataset.label} is a live-lift dataset; cluster pop-outs currently support native BAM datasets only.`;
  }
  if ((dataset as Dataset & { alt_allele?: unknown }).alt_allele) {
    return `${dataset.label} is an alternate-allele synthetic contig dataset; cluster pop-outs currently support native BAM datasets only.`;
  }
  if (dataset.data_type !== 'bam') {
    return `${dataset.label} is not a native BAM dataset; cluster pop-outs require BAM alignments.`;
  }
  if (panel.graphMemberOf || (panel as PanelConfig & { graphView?: unknown }).graphView) {
    return 'Graph panels cannot be popped out as cluster datasets yet.';
  }
  return null;
}

/**
 * Resolve which source panels a pop-out applies to under the owner linked/unlinked rule:
 * - Linked panels (shared `linkGroup` in the same label space): pop out of EACH linked dataset separately.
 * - Unlinked panels: only the invoked/selected panel.
 * - Multi-panel ClusterPanel/Overview invocation: targeted visible clustered panels (expanding any linkGroup).
 */
export function resolvePopoutSourcePanels(
  state: Pick<BrowserState, 'panels' | 'datasets' | 'selectedDatasets' | 'clusterAssignments' | 'clusterLabelSpace'>,
  invokedPanelId?: string | null,
): PanelConfig[] {
  const datasetPanels = state.panels.filter(
    (p): p is PanelConfig & { datasetId: string } => p.contentType === 'dataset' && Boolean(p.datasetId),
  );
  const hasClusters = (p: PanelConfig & { datasetId: string }) => {
    const sk = p.stateKey ?? p.datasetId;
    return Object.keys(state.clusterAssignments[sk] ?? {}).length > 0;
  };
  const spaceOf = (p: PanelConfig & { datasetId: string }) =>
    state.clusterLabelSpace?.[p.stateKey ?? p.datasetId] ?? DEFAULT_LABEL_SPACE;

  if (invokedPanelId) {
    const invoked = datasetPanels.find(p => p.id === invokedPanelId);
    if (!invoked) return [];
    if (invoked.linkGroup) {
      const space = spaceOf(invoked);
      const linked = datasetPanels.filter(
        p => p.linkGroup === invoked.linkGroup && hasClusters(p) && spaceOf(p) === space,
      );
      return linked.length ? linked : [invoked];
    }
    return [invoked];
  }

  // Invoked from ClusterPanel / Overview / Command palette:
  const visibleClustered = datasetPanels.filter(p => !p.collapsed && hasClusters(p));
  if (!visibleClustered.length) return [];

  if (state.selectedDatasets.size > 0) {
    const picked = visibleClustered.filter(p => state.selectedDatasets.has(p.id));
    if (picked.length) {
      const expanded: PanelConfig[] = [];
      const seen = new Set<string>();
      for (const p of picked) {
        if (p.linkGroup) {
          const space = spaceOf(p);
          for (const peer of visibleClustered) {
            if (peer.linkGroup === p.linkGroup && spaceOf(peer) === space && !seen.has(peer.id)) {
              seen.add(peer.id);
              expanded.push(peer);
            }
          }
        } else if (!seen.has(p.id)) {
          seen.add(p.id);
          expanded.push(p);
        }
      }
      return expanded;
    }
  }

  // No explicit selection: pick the first visible clustered panel and expand ONLY its matching
  // linkGroup + labelSpace (never scooping up unrelated unlinked panels in different label spaces; M1).
  const anchor = visibleClustered[0];
  if (anchor.linkGroup) {
    const space = spaceOf(anchor);
    return visibleClustered.filter(p => p.linkGroup === anchor.linkGroup && spaceOf(p) === space);
  }
  return [anchor];
}

/** Resolve one panel's cluster membership counts (fitted vs refilled) within its display scope. */
export function resolvePanelClusterMembership(
  state: BrowserState,
  hidden: HiddenReads,
  panel: PanelConfig,
): PanelClusterMembership | null {
  if (!panel.datasetId) return null;
  const dataset = state.datasets.find(d => d.id === panel.datasetId);
  if (!dataset) return null;
  const stateKey = panel.stateKey ?? panel.datasetId;
  const origin: ReadPoolOrigin = panel.viewportOverride
    ? {
        chrom: panel.viewportOverride.chrom,
        start: Math.floor(panel.viewportOverride.start),
        end: Math.ceil(panel.viewportOverride.end),
      }
    : {
        chrom: state.chrom,
        start: Math.floor(state.start),
        end: Math.ceil(state.end),
      };

  const unsupportedReason = popoutUnsupportedReason(dataset, panel, origin.chrom);
  // Display scope without clusterFocus so any explicitly chosen cluster's eligible reads can be popped out,
  // while still enforcing Keep only, split membership, notebook filter, active child branch, and hidden reads.
  const scope = panelDisplayScope(state as unknown as DisplayScopeState, hidden, stateKey, {
    viewport: origin,
    withFocus: false,
    datasetId: panel.datasetId,
  });

  const liveAssignments = state.clusterAssignments[stateKey] ?? {};
  const refillInfo = state.clusterRefillInfo?.[stateKey];
  const baseRaw = refillBase(refillInfo, liveAssignments);
  const reqKey = refillRequestKey(state, stateKey, hidden);
  const popoutKey = popoutRefillRequestKey(state, stateKey, hidden);
  const hasLiveRefillRecord = Boolean(refillInfo?.written && refillInfo.written === liveAssignments);
  const liveRefillCurrent = Boolean(
    hasLiveRefillRecord
    && (
      (popoutKey != null && refillIsCurrent(refillInfo, popoutKey, liveAssignments))
      || (reqKey != null && refillIsCurrent(refillInfo, reqKey, liveAssignments))
      || (popoutKey == null && reqKey == null)
    ),
  );
  const cachedRefill = liveRefillCurrent ? null : getCachedPopoutRefill(state, stateKey, hidden);
  // Never let a stale live refill (e.g., computed under an older maxDistance cutoff) override fresh cache or fit!
  const effectiveCurrentRaw = liveRefillCurrent
    ? liveAssignments
    : cachedRefill
      ? cachedRefill.assignments
      : hasLiveRefillRecord
        ? baseRaw
        : liveAssignments;
  const currentAssignments = assignmentsInScope(effectiveCurrentRaw, scope);
  const fitAssignments = assignmentsInScope(baseRaw, scope);

  const hasRefill = liveRefillCurrent || Boolean(cachedRefill);
  const isRefillStale = Boolean(hasLiveRefillRecord && !liveRefillCurrent && !cachedRefill);
  const prepSample = state.clusterPreparationSamples?.[stateKey];
  const isPreviewFit = prepSample?.method === 'displayed_reads_v1';
  const activeRefinement = activeClusterRefinement();
  const isRefinementRunning = Boolean(activeRefinement && activeRefinement.keys.includes(stateKey));
  const canRunRefill = Boolean(!isPreviewFit && popoutKey);
  const isRefillLoading = isPopoutRefillInflight(state, stateKey, hidden);
  const fitCountTotal = Object.keys(fitAssignments).length;
  const trackStatus = state.readTrackStatus?.[stateKey];
  const trackWorking = trackStatus?.working ?? 0;
  const trackSampled = Boolean((trackStatus?.samplingLevel ?? 0) > 0);
  // A displayed_only_v1 fit only clustered the displayed subset; its saved viewport uses a named
  // decode (samplingLevel === 0, working === selected_names), so never exempt it based on trackStatus.
  const isDisplayedOnlyFit = prepSample?.method === 'displayed_only_v1';
  const cappedByAnalysisLimit = Boolean(
    state.analysisSampleCount != null
    && state.analysisSampleCount > 0
    && fitCountTotal > 0
    && (fitCountTotal >= state.analysisSampleCount || (trackWorking > fitCountTotal && fitCountTotal <= state.analysisSampleCount)),
  );
  const isSampledFit = Boolean(
    (prepSample && prepSample.total_alignments > prepSample.selected_names)
    || isDisplayedOnlyFit
    || trackSampled
    || cappedByAnalysisLimit,
  );
  // Like Hide others, whenever a valid refill model exists and full refill hasn't landed yet,
  // run full working-set refill before popping out so every matching read in the BAM is included
  // immediately (not only on subsequent pan/zoom).
  const isSampledWithoutRefill = Boolean((isSampledFit || canRunRefill) && !hasRefill);
  const previewDisplayedCount = isPreviewFit
    ? (prepSample?.selected_names ?? Object.keys(fitAssignments).length)
    : 0;

  const groupLabels = state.clusterGroupLabels?.[stateKey] ?? {};
  const byCluster = new Map<number, { fit: Set<string>; current: Set<string> }>();
  for (const [rid, cid] of Object.entries(fitAssignments)) {
    let bucket = byCluster.get(cid);
    if (!bucket) { bucket = { fit: new Set(), current: new Set() }; byCluster.set(cid, bucket); }
    bucket.fit.add(rid);
  }
  for (const [rid, cid] of Object.entries(currentAssignments)) {
    let bucket = byCluster.get(cid);
    if (!bucket) { bucket = { fit: new Set(), current: new Set() }; byCluster.set(cid, bucket); }
    bucket.current.add(rid);
  }

  const order = state.clusterOrder?.[stateKey] ?? [];
  const allClusterIds = [...byCluster.keys()].sort((a, b) => {
    if (a === UNASSIGNED_CLUSTER_ID) return 1;
    if (b === UNASSIGNED_CLUSTER_ID) return -1;
    const ia = order.indexOf(a);
    const ib = order.indexOf(b);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return a - b;
  });

  const clusters: ClusterCountSummary[] = allClusterIds.map(cid => {
    const bucket = byCluster.get(cid)!;
    let refillAdded = 0;
    for (const rid of bucket.current) {
      if (!bucket.fit.has(rid)) refillAdded += 1;
    }
    const named = groupLabels[cid];
    const label = named || (cid === UNASSIGNED_CLUSTER_ID ? 'Unassigned' : `Cluster ${cid}`);
    return {
      clusterId: cid,
      label,
      color: getClusterColor(cid),
      totalCount: bucket.current.size,
      fitCount: bucket.fit.size,
      refillCount: refillAdded,
    };
  });

  return {
    panel,
    dataset,
    stateKey,
    origin,
    scope,
    currentAssignments,
    fitAssignments,
    clusters,
    hasRefill,
    isRefillStale,
    isSampledWithoutRefill,
    isPreviewFit,
    isRefinementRunning,
    isRefillLoading,
    canRunRefill,
    previewDisplayedCount,
    unsupportedReason,
  };
}

/** Selected member IDs for one panel + cluster list under the chosen membership policy ('current' | 'fit'). */
export function selectPanelMembers(
  info: PanelClusterMembership,
  clusterIds: number[],
  membership: PopOutMembership,
): { members: string[]; fitMembers: string[]; refillAdded: number } {
  const cidSet = new Set(clusterIds);
  const fitMembers = canonicalMembers(
    Object.entries(info.fitAssignments)
      .filter(([, cid]) => cidSet.has(cid))
      .map(([rid]) => rid),
  );
  if (membership === 'fit') {
    return { members: fitMembers, fitMembers, refillAdded: 0 };
  }
  const currentMembers = canonicalMembers(
    Object.entries(info.currentAssignments)
      .filter(([, cid]) => cidSet.has(cid))
      .map(([rid]) => rid),
  );
  const fitSet = new Set(fitMembers);
  const refillAdded = currentMembers.filter(r => !fitSet.has(r)).length;
  return { members: currentMembers, fitMembers, refillAdded };
}

/** Deterministic pop-out name ("WT · Cluster 3", "WT · Clusters 3 + 7") with "(2)" collision suffixes. */
export function buildPopoutDatasetName(
  dataset: Dataset,
  clusterIds: number[],
  groupLabels: Record<number, string> | undefined,
  existingNames: Set<string>,
): string {
  const srcName = getDatasetDisplayLabel(dataset, 28);
  let base: string;
  if (clusterIds.length === 1) {
    const cid = clusterIds[0];
    const cname = groupLabels?.[cid] || (cid === UNASSIGNED_CLUSTER_ID ? 'Unassigned' : `Cluster ${cid}`);
    base = `${srcName} · ${cname}`;
  } else {
    const anyNamed = clusterIds.some(cid => Boolean(groupLabels?.[cid]));
    if (anyNamed) {
      base = `${srcName} · ${clusterIds.map(cid => groupLabels?.[cid] || getClusterLabel(cid, true)).join(' + ')}`;
    } else {
      base = `${srcName} · Clusters ${clusterIds.map(cid => (cid === UNASSIGNED_CLUSTER_ID ? 'Unassigned' : String(cid))).join(' + ')}`;
    }
  }
  if (!existingNames.has(base)) {
    existingNames.add(base);
    return base;
  }
  let n = 2;
  while (existingNames.has(`${base} (${n})`)) n += 1;
  const unique = `${base} (${n})`;
  existingNames.add(unique);
  return unique;
}

/** Whether a pop-out dataset's panel is currently viewing outside its fitted region. */
export function popoutOutsideFittedRegion(
  pool: Pick<ReadPoolDescriptor, 'origin' | 'fitted_region'> | null | undefined,
  view: { chrom: string; start: number; end: number },
): boolean {
  if (!pool) return false;
  const region = pool.fitted_region ?? pool.origin;
  if (!region || !view.chrom) return false;
  return !sameChrom(view.chrom, region.chrom) || view.end <= region.start || view.start >= region.end;
}

/** Whether `view` is already covered by one of the pop-out's materialized windows. */
export function viewCoveredByPoolWindows(
  pool: Pick<ReadPoolDescriptor, 'origin' | 'windows'> | null | undefined,
  view: { chrom: string; start: number; end: number },
): boolean {
  if (!pool) return false;
  const wins = pool.windows?.length ? pool.windows : [pool.origin];
  return wins.some(w => sameChrom(w.chrom, view.chrom) && w.start <= view.start && w.end >= view.end);
}

/** Capture the current fit model for a specific panel stateKey only when the global model
 * is still valid (non-null signature, not invalidated by cluster edits/merges) and belongs to
 * the panel's label space (H7). Returns null otherwise so the server uses the source's own stored model. */
export function captureFitModelSnapshot(state: BrowserState, stateKey?: string): Record<string, unknown> | null {
  if (!state.clusterModelSignature) return null;
  if (stateKey) {
    const panelSpace = state.clusterLabelSpace?.[stateKey] ?? DEFAULT_LABEL_SPACE;
    const modelSpace = state.clusterModelLabelSpace ?? DEFAULT_LABEL_SPACE;
    if (panelSpace !== modelSpace) return null;
  }
  const patterns = state.clusterPatterns ?? {};
  const centroids = state.clusterCentroids ?? {};
  const peaks = state.clusterPeakRegions ?? [];
  if (!peaks.length && !Object.keys(patterns).length && !Object.keys(centroids).length) return null;
  return {
    chrom: state.chrom,
    start: Math.floor(state.start),
    end: Math.ceil(state.end),
    patterns,
    centroids,
    peak_widths: state.clusterPeakWidths ?? null,
    peak_regions: peaks,
    feature_rules: state.clusterFeatureRules ?? null,
    subnucleosomal_threshold: state.subnucleosomalThreshold,
    accessibility_threshold: state.accessibilityThreshold,
    overlap_mode: state.dynamicOverlapMode,
    max_distance: state.clusterRefillMaxDistance,
    metric_cohort: state.clusterMetricCohort ?? null,
    sample_seed: state.analysisSampleSeed ?? null,
    label_space: state.clusterModelLabelSpace ?? null,
    model_signature: state.clusterModelSignature ?? null,
  };
}
