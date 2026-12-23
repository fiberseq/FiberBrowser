/**
 * Per-read states of selected features (footprint classes, plugin packs' kinds): browser/routers/features.py.
 * '1' member, '0' evaluated and not a member, '.' not evaluated (or a read name whose molecules disagree).
 */
import { variantStatesConflictOptions, variantStatesPolicy, variantStatesSnpParams } from './variantStatesPolicy';
import { fetchJson } from './sharedFetch';
import { featureKindDef, type FeatureRef } from '../stores/featureStore';
import { useBrowserStore } from '../stores/browserStore';

/** A ref of a hub set (fiberhmm-scan sets: `hub:<16 hex>`): its states come from the scan provider. */
export const isHubSource = (source: string): boolean => source.startsWith('hub:');

export interface FeatureStateInfo {
  kind: FeatureRef['kind']; source: string; id: string; dataset_id: string | null;
  /** The datasets the feature applies to (a run's datasets; a class's own dataset). */
  datasets: string[];
  label: string;
  span: [number, number] | null;
  members: Record<string, number>;
  evaluated: Record<string, number>;
}

export interface FeatureStates {
  features: FeatureStateInfo[];
  /** dataset -> read name -> one character per feature, in request order. */
  by_dataset: Record<string, Record<string, string>>;
}

/** 3.2.1 (Variants V5): every variant ref (SVs, SNP hits, lift differences, graph bubbles) carries the shared evidence
 *  policy in its stateSpec (services/variant_states.py hit_policy), so every reader of per-read states (the hub's
 *  Combinations, Associate, Quantify by selection, Differential, Find's Δ / q) and Variants › Genotype count the same
 *  reads the same way. The Variants feature registers the provider; without it, no policy (3.2.0's rules). */
export { setVariantStatesPolicy } from './variantStatesPolicy';
const VARIANT_REF_KINDS = new Set(['sv', 'var-snp', 'var-diff', 'graph-bubble']);
const VARIANT_TYPE_IDS = new Set(['var.sv', 'var.snp', 'var.diff', 'graph.bubble']);
/** The policy's identity, for caches of states (a change refetches). */
export const variantStatesPolicyKey = (): string => JSON.stringify([variantStatesPolicy(), variantStatesConflictOptions(), variantStatesSnpParams()]);
export const isVariantStateRef = (f: FeatureRef): boolean => VARIANT_REF_KINDS.has(f.kind as string) || VARIANT_TYPE_IDS.has(f.hubHit?.typeId ?? '');
function withVariantPolicy(f: FeatureRef) {
  const hit = f.hubHit!;
  const policy = isVariantStateRef(f) ? variantStatesPolicy() : null;
  if (!policy) return hit;
  const conflicts = variantStatesConflictOptions();
  const snpParams = variantStatesSnpParams();
  return { ...hit, stateSpec: { ...hit.stateSpec, policy, ...(conflicts ? { conflict_options: conflicts } : {}),
    ...(snpParams ? { snp_params: snpParams } : {}) } };
}

/** A feature ref as the states providers take it (also /api/plots/differential's refs). Per-dataset kinds (footprint
 *  classes, SVs) carry their dataset; a hub set's ref may name one to restrict to it. */
// A selected hub hit carries its entry (hubHit) for the selection's sake; the providers get it only when it holds a
// stateSpec (what selectionRefs sends: scan hits are read by their set and hit ids).
export const stateRefBody = (f: FeatureRef) => ({ kind: f.kind, source: f.source, id: f.id, ...(f.hubHit?.stateSpec ? { hub_hit: withVariantPolicy(f) } : {}),
  ...(f.datasetId && (featureKindDef(f.kind)?.perDataset || isHubSource(f.source)) ? { dataset_id: f.datasetId } : {}) });

/** Refs per /api/features/states request: the server takes at most this many (services/feature_states.py
 *  MAX_FEATURES; browser_client.py HUB_FEATURE_STATE_BATCH batches the same way). */
export const FEATURE_STATES_BATCH = 16;

/** With Spanning reads only on, the view the shown reads span (the server keeps a run's reads that span it; merge
 *  audit 63 Codex r1 #7). */
export function spanningView(s: Pick<ReturnType<typeof useBrowserStore.getState>, 'spanningOnly' | 'chrom' | 'start' | 'end'> = useBrowserStore.getState()):
  { view?: { chrom: string; start: number; end: number } } {
  return s.spanningOnly && s.chrom ? { view: { chrom: s.chrom, start: Math.floor(s.start), end: Math.ceil(s.end) } } : {};
}

/** Whose reads a footprint class's states cover: 'current' (the reads the read filters keep now; the default) or 'run'
 *  (every read its Find classes run evaluated: Quantify's "Family shares over: Run"). */
export type StatesPopulation = 'current' | 'run';

const postFeatureStates = (features: FeatureRef[], population: StatesPopulation = 'current') => fetchJson<FeatureStates>('/api/features/states', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ features: features.map(stateRefBody), ...(population === 'run' ? { population } : {}), ...spanningView() }),
});

/** Per-read states of any number of refs: batches of FEATURE_STATES_BATCH, merged in request order (one character per
 *  ref; '.' where a batch does not know the read, as the server writes for a feature that does not evaluate it). */
export async function getFeatureStates(features: FeatureRef[], population: StatesPopulation = 'current'): Promise<FeatureStates> {
  if (features.length <= FEATURE_STATES_BATCH) return postFeatureStates(features, population);
  const batches: FeatureRef[][] = [];
  for (let i = 0; i < features.length; i += FEATURE_STATES_BATCH) batches.push(features.slice(i, i + FEATURE_STATES_BATCH));
  const parts = await Promise.all(batches.map(b => postFeatureStates(b, population)));
  const n = features.length;
  const rows: Record<string, Record<string, string[]>> = {};
  const merged: FeatureStates = { ...parts[0], features: parts.flatMap(p => p.features), by_dataset: {} };
  parts.forEach((part, b) => {
    const offset = b * FEATURE_STATES_BATCH;
    for (const [ds, reads] of Object.entries(part.by_dataset ?? {})) {
      const dst = (rows[ds] ??= {});
      for (const [read, chars] of Object.entries(reads)) {
        const row = (dst[read] ??= new Array<string>(n).fill('.'));
        for (let k = 0; k < chars.length; k++) row[offset + k] = chars[k];
      }
    }
  });
  for (const [ds, reads] of Object.entries(rows)) merged.by_dataset[ds] = Object.fromEntries(Object.entries(reads).map(([r, c]) => [r, c.join('')]));
  return merged;
}
