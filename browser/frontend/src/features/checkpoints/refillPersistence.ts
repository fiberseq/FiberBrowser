/**
 * Portable persistence for completed cluster refill results (Checkpoints Phase 1).
 *
 * Separates the fit's original assignments (`clusterAssignments` in saved JSON) from
 * the completed refill layer (`savedClusterRefills`), preserving exact working-set
 * membership and added assignments. On restore (session import or checkpoint restore),
 * validates compatibility and reconstructs both the live working-set map and
 * `clusterRefillInfo` (`base`, `written === clusterAssignments[key]`, fresh runtime
 * `requestKey`) so:
 *   1. Reopening does NOT trigger a duplicate `/api/assign_to_clusters` refill pass.
 *   2. Turning refill off or showing all clusters still restores the exact original fit (`base`).
 *   3. Merge / dissolve / fit-only exports keep acting on the original fit.
 */
import type { BrowserState } from '../../stores/browserStore';
import { normalizeClusterFeatureRules } from '../../stores/utils';
import type { HiddenReads } from '../../utils/panelDisplayScope';
import { scopeDigestOf } from '../../utils/panelDisplayScope';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import type { ClusterRefillInfo } from '../clusterRefill/clusterRefill';
import { hidesClusters, refillIsCurrent } from '../clusterRefill/clusterRefill';
import { qualityGate, refillModelSpace, refillRequestKey, refillScope, type QualityGate } from '../clusterRefill/useClusterRefill';

export interface SavedClusterRefill {
  stateKey: string;
  datasetId: string;
  chrom: string;
  start: number;
  end: number;
  modelDigest: string;
  scopeDigest: string;
  readPolicyKey: string;
  qualityFiltersKey: string;
  spanningOnly: boolean;
  dynamicOverlapMode: string;
  subnucleosomalThreshold: number;
  accessibilityThreshold: number;
  analysisSampleSeed: string;
  clusterFeatureRulesJson: string;
  maxDistance: number;
  /** Exact working-set read IDs present in the refill's written map (excludes out-of-scope fit reads). */
  workingReadIds: string[];
  /** Assignments added by refill (only reads absent from `base`). */
  addedAssignments: Record<string, number>;
  counts: Record<string, number>;
  total: number;
  added: number;
  labelSpace: string | null;
}

function stableHash(text: string): string {
  // Deterministic 64-bit FNV-1a pair (sync, zero WebCrypto dependency in jsdom/SSR).
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b9;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 ^= ch;
    h1 = Math.imul(h1, 0x01000193);
    h2 ^= ch;
    h2 = Math.imul(h2, 0x85ebca6b);
  }
  return `${(h1 >>> 0).toString(16).padStart(8, '0')}${(h2 >>> 0).toString(16).padStart(8, '0')}`;
}

function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return `{${keys.map(k => `${JSON.stringify(k)}:${canonicalJson(obj[k])}`).join(',')}}`;
}

/** Deterministic content digest of the active cluster model (no runtime object identities). */
export function computeClusterModelDigest(s: BrowserState): string {
  const patterns = s.clusterPatterns ?? {};
  const centroids = s.clusterCentroids ?? {};
  const useCentroids = Object.keys(patterns).length === 0 && Object.keys(centroids).length > 0;
  const payload = {
    kind: useCentroids ? 'centroids' : 'patterns',
    model: useCentroids ? centroids : patterns,
    peakWidths: useCentroids ? (s.clusterPeakWidths ?? null) : null,
    peakRegions: s.clusterPeakRegions ?? [],
    signature: s.clusterModelSignature ?? null,
    labelSpace: refillModelSpace(s),
    metricCohort: s.clusterMetricCohort ?? null,
  };
  return stableHash(canonicalJson(payload));
}

/**
 * Serialize every live cluster refill into a portable map keyed by panel `stateKey`.
 * Returns `undefined` when no panel currently holds live refill assignments.
 */
export function serializeClusterRefills(
  s: BrowserState,
  hidden: HiddenReads = {},
): Record<string, SavedClusterRefill> | undefined {
  const infoMap = s.clusterRefillInfo ?? {};
  const out: Record<string, SavedClusterRefill> = {};
  const modelDigest = computeClusterModelDigest(s);
  const qualityKey = shownQualityKey(s);
  const policyKey = readPolicyKeyOf(s as never);
  // R17-H05 / R18-M03: Derive rules JSON from the EXACT same normalized rules array that
  // serializeState writes into frontend.clusterFeatureRules, serialized with canonical key order.
  const rulesJson = canonicalJson(normalizeClusterFeatureRules(s.clusterFeatureRules ?? []));

  for (const [key, info] of Object.entries(infoMap)) {
    if (!info || !info.written || info.written !== s.clusterAssignments[key] || !info.base) continue;
    const panel = s.panels.find(p => p.contentType === 'dataset' && p.datasetId && (p.stateKey ?? p.datasetId) === key);
    if (!panel?.datasetId) continue;
    // Validate that the refill's producing requestKey still matches current view/policy/model/quality settings.
    const currentReqKey = refillRequestKey(s, key, hidden);
    if (!currentReqKey || !refillIsCurrent(info, currentReqKey, s.clusterAssignments[key], qualityKey)) continue;

    const base = info.base;
    const written = info.written;
    const workingReadIds: string[] = [];
    const addedAssignments: Record<string, number> = {};
    for (const [rid, label] of Object.entries(written)) {
      workingReadIds.push(rid);
      if (!Object.prototype.hasOwnProperty.call(base, rid)) {
        addedAssignments[rid] = Number(label);
      }
    }

    out[key] = {
      stateKey: key,
      datasetId: panel.datasetId,
      chrom: s.chrom,
      start: s.start,
      end: s.end,
      modelDigest,
      scopeDigest: scopeDigestOf(refillScope(s, key, hidden)),
      readPolicyKey: policyKey,
      qualityFiltersKey: qualityKey,
      spanningOnly: Boolean(s.spanningOnly),
      dynamicOverlapMode: String(s.dynamicOverlapMode ?? 'aggressive'),
      subnucleosomalThreshold: Number(s.subnucleosomalThreshold),
      accessibilityThreshold: Number(s.accessibilityThreshold),
      analysisSampleSeed: String(s.analysisSampleSeed ?? ''),
      clusterFeatureRulesJson: rulesJson,
      maxDistance: Number(s.clusterRefillMaxDistance),
      workingReadIds,
      addedAssignments,
      counts: { ...(info.counts ?? {}) },
      total: Number(info.total ?? workingReadIds.length),
      added: Object.keys(addedAssignments).length,
      labelSpace: info.labelSpace ?? s.clusterLabelSpace?.[key] ?? null,
    };
  }

  return Object.keys(out).length > 0 ? out : undefined;
}

export interface RestoredRefillBundle {
  clusterAssignments: Record<string, Record<string, number>>;
  clusterRefillInfo: Record<string, ClusterRefillInfo>;
  clusterLabelSpace: Record<string, string>;
  restoredKeys: string[];
  rejectedKeys: Record<string, string>;
}

/**
 * Validate and reconstruct saved cluster refills against the freshly restored store state.
 * Preserves fitted labels from `base`, builds exact working-set maps, binds `info.written`
 * by object identity to the restored `clusterAssignments[key]`, and computes a fresh runtime
 * `requestKey` so `useClusterRefill` recognizes the pass as already current.
 */
export function restoreSavedClusterRefills(
  rawSaved: unknown,
  s: BrowserState,
  hidden: HiddenReads = {},
  gate: QualityGate = qualityGate(s, useConfirmedQualityFilters.getState()),
): RestoredRefillBundle {
  const clusterAssignments: Record<string, Record<string, number>> = { ...s.clusterAssignments };
  const clusterRefillInfo: Record<string, ClusterRefillInfo> = {};
  const clusterLabelSpace: Record<string, string> = { ...(s.clusterLabelSpace ?? {}) };
  const restoredKeys: string[] = [];
  const rejectedKeys: Record<string, string> = {};

  if (!rawSaved || typeof rawSaved !== 'object' || Array.isArray(rawSaved)) {
    return { clusterAssignments, clusterRefillInfo, clusterLabelSpace, restoredKeys, rejectedKeys };
  }

  const currentModelDigest = computeClusterModelDigest(s);
  const currentQualityKey = shownQualityKey(s);
  const currentPolicyKey = readPolicyKeyOf(s as never);
  // R17-H05 / R18-M03: Compare normalized canonical rules so key order and idempotent defaults match.
  const currentRulesJson = canonicalJson(normalizeClusterFeatureRules(s.clusterFeatureRules ?? []));
  const modelSpace = refillModelSpace(s);

  for (const [key, raw] of Object.entries(rawSaved as Record<string, unknown>)) {
    if (!raw || typeof raw !== 'object') continue;
    const saved = raw as Partial<SavedClusterRefill>;
    const panel = s.panels.find(p => p.contentType === 'dataset' && p.datasetId && (p.stateKey ?? p.datasetId) === key);
    if (!panel?.datasetId) {
      rejectedKeys[key] = 'panel_missing';
      continue;
    }
    if (!s.clusterRefill || !hidesClusters(s.clusterFocus?.[key])) {
      rejectedKeys[key] = 'refill_inactive_or_unfocused';
      continue;
    }
    if (saved.datasetId && saved.datasetId !== panel.datasetId) {
      rejectedKeys[key] = 'dataset_mismatch';
      continue;
    }
    if (saved.chrom !== s.chrom || Number(saved.start) !== s.start || Number(saved.end) !== s.end) {
      rejectedKeys[key] = 'viewport_mismatch';
      continue;
    }
    if (saved.modelDigest && saved.modelDigest !== currentModelDigest) {
      rejectedKeys[key] = 'model_digest_mismatch';
      continue;
    }
    const currentScopeDigest = scopeDigestOf(refillScope(s, key, hidden));
    if (saved.scopeDigest && saved.scopeDigest !== currentScopeDigest) {
      rejectedKeys[key] = 'scope_digest_mismatch';
      continue;
    }
    if (saved.readPolicyKey && saved.readPolicyKey !== currentPolicyKey) {
      rejectedKeys[key] = 'read_policy_mismatch';
      continue;
    }
    if (saved.qualityFiltersKey && saved.qualityFiltersKey !== currentQualityKey) {
      rejectedKeys[key] = 'quality_filters_mismatch';
      continue;
    }
    if (saved.clusterFeatureRulesJson) {
      let savedRulesCanon: string | null = null;
      try {
        savedRulesCanon = canonicalJson(normalizeClusterFeatureRules(JSON.parse(saved.clusterFeatureRulesJson)));
      } catch {
        savedRulesCanon = null;
      }
      if (savedRulesCanon === null || savedRulesCanon !== currentRulesJson) {
        rejectedKeys[key] = 'feature_rules_mismatch';
        continue;
      }
    }
    if (typeof saved.maxDistance === 'number' && saved.maxDistance !== Number(s.clusterRefillMaxDistance)) {
      rejectedKeys[key] = 'max_distance_mismatch';
      continue;
    }
    const base = clusterAssignments[key];
    if (!base || Object.keys(base).length === 0) {
      rejectedKeys[key] = 'missing_fit_base';
      continue;
    }
    const reqKey = refillRequestKey(s, key, hidden, gate);
    if (!reqKey) {
      rejectedKeys[key] = 'panel_not_refill_eligible';
      continue;
    }
    if (!Array.isArray(saved.workingReadIds)) {
      rejectedKeys[key] = 'missing_working_read_ids';
      continue;
    }
    if (!saved.addedAssignments || typeof saved.addedAssignments !== 'object' || Array.isArray(saved.addedAssignments)) {
      rejectedKeys[key] = 'missing_added_assignments';
      continue;
    }

    const addedMap = saved.addedAssignments as Record<string, unknown>;
    const finalMap: Record<string, number> = {};
    const recomputedCounts: Record<string, number> = {};
    const seenReads = new Set<string>();
    let addedCount = 0;
    let membershipError: string | null = null;

    for (const rid of saved.workingReadIds) {
      if (typeof rid !== 'string' || !rid || seenReads.has(rid)) {
        membershipError = 'invalid_working_read_ids';
        break;
      }
      seenReads.add(rid);
      let label: number;
      if (Object.prototype.hasOwnProperty.call(base, rid)) {
        label = Number(base[rid]);
        if (!Number.isInteger(label)) {
          membershipError = 'invalid_base_assignment';
          break;
        }
      } else if (Object.prototype.hasOwnProperty.call(addedMap, rid)) {
        const rawAdded = addedMap[rid];
        if (typeof rawAdded !== 'number' || !Number.isInteger(rawAdded)) {
          membershipError = 'invalid_added_assignment';
          break;
        }
        label = rawAdded;
        addedCount += 1;
      } else {
        // R14-H12: NEVER silently drop a working read whose assignment is missing!
        membershipError = 'missing_working_read_assignment';
        break;
      }
      finalMap[rid] = label;
      const ck = String(label);
      recomputedCounts[ck] = (recomputedCounts[ck] ?? 0) + 1;
    }
    // R16-H06: Bidirectional membership — every addedAssignments read MUST belong to workingReadIds!
    if (!membershipError) {
      for (const arid of Object.keys(addedMap)) {
        if (!seenReads.has(arid)) {
          membershipError = 'outside_added_assignment';
          break;
        }
      }
    }

    if (membershipError || Object.keys(finalMap).length !== saved.workingReadIds.length) {
      rejectedKeys[key] = membershipError ?? 'shortened_working_set';
      continue;
    }
    if (typeof saved.total === 'number' && saved.total !== saved.workingReadIds.length) {
      rejectedKeys[key] = 'inconsistent_refill_total';
      continue;
    }
    if (typeof saved.added === 'number' && saved.added !== addedCount) {
      rejectedKeys[key] = 'inconsistent_refill_added';
      continue;
    }
    if (saved.counts && typeof saved.counts === 'object' && !Array.isArray(saved.counts)) {
      const savedKeys = Object.keys(saved.counts);
      const actualKeys = Object.keys(recomputedCounts);
      const countsMatch =
        savedKeys.length === actualKeys.length
        && actualKeys.every(k => Number((saved.counts as Record<string, unknown>)[k]) === recomputedCounts[k]);
      if (!countsMatch) {
        rejectedKeys[key] = 'inconsistent_refill_counts';
        continue;
      }
    }

    const priorSpace = saved.labelSpace ?? clusterLabelSpace[key];
    clusterAssignments[key] = finalMap;
    if (modelSpace) {
      clusterLabelSpace[key] = modelSpace;
    }
    clusterRefillInfo[key] = {
      requestKey: reqKey,
      total: Object.keys(finalMap).length,
      counts: recomputedCounts,
      added: addedCount,
      base,
      written: finalMap,
      ...(priorSpace ? { labelSpace: priorSpace } : {}),
      restoredQualityKey: currentQualityKey,
    };
    restoredKeys.push(key);
  }

  return { clusterAssignments, clusterRefillInfo, clusterLabelSpace, restoredKeys, rejectedKeys };
}
