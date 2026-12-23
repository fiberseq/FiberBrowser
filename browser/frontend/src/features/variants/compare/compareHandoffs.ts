/**
 * Compare's hand-offs to the Feature hub (3.2.1 Variants, V6; design §2.5): "Take it further".
 * - Open in Hub › Quantify: comparison = the selection (the selected variants' genotype groups, per dataset: the
 *   groups Variants › Genotype shows), with the compared variant in the one selection;
 * - Differential: two datasets, the selected variants as features (Compare › Differential, features = hub selection);
 * - Associate with a class: Associate M1 with the variant's set as A (carriage vs class membership).
 * Each returns a notice (why it could not open, or what it did), or null.
 */
import { useBrowserStore } from '../../../stores/browserStore';
import { isFeatureIn, type FeatureRef } from '../../../stores/featureStore';
import type { HubSelected } from '../../hub/hubState';
import { isVariantStateRef } from '../../../api/features';
import { hubWorkspaceEnabled } from '../../plots/hubWorkspaceFlag';
import { setWorkspace } from '../../plots/workspace';
import { storedHubTab } from '../../hub/tabRegistry';
import { openDifferentialInHub, openQuantifyInHub } from '../../hub/hubCompare';
import { setPendingAssocSeed } from '../../hub/assocSeedStore';
import { DEFAULT_DIFF_SETTINGS } from '../../plots/plotModel';
import { svClusterOfFeature } from '../svFeatures';
import type { PoolDataset } from '../findModel';
import type { VariantRef } from '../variantsState';

/** An SV ref with the hub hit the SV row's provider gives it (features/variants/hubProvider.ts): per-read states. */
export function withHubHit(f: VariantRef): VariantRef {
  if (f.hubHit || f.kind !== 'sv') return f;
  // A pooled Find row's tick: each dataset by its own rule (Codex audit 63 G3 #3).
  if (f.pooledHit) return { ...f, hubHit: f.pooledHit };
  // (with its shape: a replacement's replaced span, a deletion's end; Codex audit 63 G3 #17)
  const sv = svClusterOfFeature(f);
  if (!sv || !f.chrom || !f.datasetId) return f;
  const shaped = sv.ref_len != null && sv.alt_len != null;
  const refEnd = shaped || (sv.t === 'D' && sv.end > sv.ref + 1) ? sv.end : sv.t === 'D' ? sv.ref + sv.len : null;
  const end = refEnd ?? sv.ref;
  const hit = { setId: 'browser:sv', hitId: `sv:${f.chrom}:${sv.t}:${sv.ref}:${sv.len}`, typeId: 'var.sv', chrom: f.chrom, start: sv.ref, end,
    anchor: sv.ref, hasStates: true, stateSpec: { kind: 'sv', t: sv.t, length: sv.len, ...(refEnd != null ? { ref_end: refEnd } : {}) },
    datasets: [f.datasetId], label: f.label } as unknown as HubSelected;
  return { ...f, hubHit: hit };
}

/** The compared variant in the one selection (added to it, not replacing it). */
function ensureSelected(focus: VariantRef | undefined): void {
  const s = useBrowserStore.getState();
  const ref = focus ? withHubHit(focus) as FeatureRef : null;
  // Refs already selected are upgraded with their hub hit (a pooled tick's per-dataset rules, a replacement's shape),
  // never handed over bare (Codex audit 63 G4 #10).
  let changed = false;
  const upgraded = s.selectedFeatures.map(f => {
    if (f.kind !== 'sv' || f.hubHit) return f;
    // The matching focus's hit first (a pooled Find row's per-dataset rules, a replacement's shape): never a generic
    // browser:sv hit built from the bare ref when the focus holds the richer one (Codex audit 63 G5 #11).
    const next = (ref?.hubHit && isFeatureIn([f], ref) && !(f as VariantRef).pooledHit ? { ...f, hubHit: ref.hubHit } : withHubHit(f as VariantRef)) as FeatureRef;
    if (next !== f) changed = true;
    return next;
  });
  if (changed) s.setSelectedFeatures(upgraded);
  if (ref && !isFeatureIn(useBrowserStore.getState().selectedFeatures, ref)) useBrowserStore.getState().selectFeature(ref, true);
}

const variantStates = () => useBrowserStore.getState().selectedFeatures.filter(f => isVariantStateRef(f) && f.hubHit?.stateSpec);

export function handOffQuantify(focus: VariantRef | undefined): string | null {
  ensureSelected(focus);
  useBrowserStore.getState().updateQuantSpec({ comparison: 'selection', reference: null });
  const why = openQuantifyInHub();
  if (why) return why;
  return variantStates().length ? null
    : 'Hub › Quantify compares the selection\'s genotype groups: tick this variant in Find (its per-read states come from there).';
}

export function handOffDifferential(pool: PoolDataset[], focus: VariantRef | undefined): string | null {
  const ds = pool.filter(d => d.kind !== 'other');
  if (ds.length !== 2) return `Differential compares two datasets: ${ds.length} ${ds.length === 1 ? 'is' : 'are'} pooled here. Open two read panels (or close the others).`;
  ensureSelected(focus);
  const current = useBrowserStore.getState().hubCompare?.diff;
  return openDifferentialInHub({ groupBy: 'dataset', diff: { ...(current?.diff ?? DEFAULT_DIFF_SETTINGS), features: 'hub-selection', sideA: [ds[0].id], sideB: [ds[1].id] } });
}

/** The hub set a variant's per-read carriage is listed under (Associate's A). */
export function hubSetOf(focus: VariantRef): string | null {
  if (focus.hubHit?.setId) return focus.hubHit.setId;
  const kind = focus.kind as string;
  if (kind === 'sv') return 'browser:sv';
  if (kind === 'var-diff') return focus.datasetId ? `browser:diff:${focus.datasetId}` : String(focus.source ?? '') || null;
  if (kind === 'graph-bubble') return String(focus.source ?? '') || null;
  return null;
}

export function handOffAssociate(focus: VariantRef | undefined): string | null {
  if (!focus) return 'Pick a variant to compare first.';
  const aKey = hubSetOf(focus);
  if (!aKey) return 'This variant has no hub set to associate.';
  ensureSelected(focus);
  setPendingAssocSeed({ aKey, mode: 'M1' });
  const flag = hubWorkspaceEnabled();
  useBrowserStore.getState().setFeatureHub(h => ({ ui: { ...h.ui, offset: 0, tab: storedHubTab('assoc', flag) } }));
  if (!flag) {
    // The docked (3.1.1) hub opens with the panel.
    useBrowserStore.getState().openAnalysisPanel('feature-hub' as never);
    return null;
  }
  setWorkspace('hub');
  return null;
}
