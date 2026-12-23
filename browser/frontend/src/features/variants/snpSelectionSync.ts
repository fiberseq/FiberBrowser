/**
 * One selection for SNPs (3.2.1 V5): the SNPs Genotype groups by are the one selection's SNP refs (`selectedFeatures`,
 * kind `var-snp`: what Find's ticks, the hub and Python's `select_variants` / `select_classes` write) and the SNP
 * channel's ticks (`variants.selected`). One store subscription keeps the channel's ticks in step with the one
 * selection, whatever changed it: a SNP ref leaving it (replaced, removed, cleared, from the browser or from Python)
 * leaves `variants.selected`; a SNP ref joining it joins `variants.selected`. (A SNP ticked only in the SNP channel
 * stays the channel's: a session's saved ticks are never dropped by a selection that did not hold them.) While Variants
 * is closed, the ticks it remembers for its next open (panelMemory) follow the same way, so reopening never brings back
 * SNPs the selection lost meanwhile (Codex r1 HIGH 5).
 */
import { useBrowserStore } from '../../stores/browserStore';
import { updateRememberedPanelFields } from '../panelMemory';
import type { FeatureRef } from '../../stores/featureStore';
import { snpChromOfRef, snpIdOfRef } from './genotypeModel';
import { ticksOn, updateVariantsState, VARIANTS_PANEL, withTicksOn, type VariantsPanelState } from './variantsState';
import { canonicalChrom } from './variantIdentity';
import { variantsClassic } from './variantsClassicFlag';

const idsOf = (features: readonly FeatureRef[]) => new Set(features.map(snpIdOfRef).filter((x): x is string => Boolean(x)));

/** The SNP channel's ticks after the one selection changed from `prev` to `next` (null: no change). */
export function snpsAfterFeatures(selected: readonly string[], prev: readonly FeatureRef[], next: readonly FeatureRef[]): string[] | null {
  const p = idsOf(prev), n = idsOf(next);
  const removed = [...p].filter(id => !n.has(id));
  const added = [...n].filter(id => !p.has(id) && !selected.includes(id));
  if (!removed.length && !added.length) return null;
  const out = [...selected.filter(id => !removed.includes(id)), ...added];
  return out.length === selected.length && out.every((x, i) => x === selected[i]) ? null : out;
}

type Ticks = Pick<VariantsPanelState, 'selected' | 'selectedOn'>;

/** The SNP refs as (chromosome, id) ticks (Codex audit 63 m1 #5: one id on two chromosomes is two calls). */
function ticksOf(features: readonly FeatureRef[]): Map<string, { chrom: string | null; id: string }> {
  const out = new Map<string, { chrom: string | null; id: string }>();
  for (const f of features) {
    const id = snpIdOfRef(f);
    const chrom = snpChromOfRef(f);   // (its own, else its id's: G4 #11)
    if (id) out.set(`${chrom ? canonicalChrom(chrom) : ''}|${id}`, { chrom: chrom ?? null, id });
  }
  return out;
}

/** The ticks after the one selection changed from `prev` to `next`, by chromosome (null: no change): a SNP ref leaving
 *  takes its tick on its chromosome, one joining ticks it there; channel-only ticks stay. */
export function ticksAfterFeatures(ticks: Ticks | undefined, prev: readonly FeatureRef[], next: readonly FeatureRef[]): Required<Ticks> | null {
  const p = ticksOf(prev), n = ticksOf(next);
  let t: Required<Ticks> = { selected: [...(ticks?.selected ?? [])], selectedOn: { ...(ticks?.selectedOn ?? {}) } };
  let changed = false;
  for (const [k, { chrom, id }] of p) {
    if (n.has(k)) continue;
    const on = ticksOn(t, chrom);
    if (on.includes(id)) { t = withTicksOn(t, chrom, on.filter(x => x !== id)); changed = true; }
  }
  for (const [k, { chrom, id }] of n) {
    if (p.has(k)) continue;
    const on = ticksOn(t, chrom);
    if (!on.includes(id)) { t = withTicksOn(t, chrom, [...on, id]); changed = true; }
  }
  return changed ? t : null;
}

let syncing = false;

/** A notebook replaced the selection with variant refs (select_variants): the SNP channel's ticks become exactly
 *  theirs, channel-only ticks included (Codex audit 63 m2 #14: an earlier channel tick stayed a Genotype input). */
export function replaceSnpTicks(features: readonly FeatureRef[]): void {
  // (each on its ref's chromosome)
  const ticks = ticksAfterFeatures(undefined, [], features) ?? { selected: [], selectedOn: {} };
  const panel = useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_PANEL);
  if (panel) { updateVariantsState(ticks); return; }
  updateRememberedPanelFields(VARIANTS_PANEL, kept => {
    const v = kept.variants as Ticks | undefined;
    return v ? { ...kept, variants: { ...v, ...ticks } } : null;
  });
}

/** Keep the two in step (registered once by the Variants feature). Returns the unsubscribe. */
export function startSnpSelectionSync(): () => void {
  let prevFeatures = useBrowserStore.getState().selectedFeatures;
  return useBrowserStore.subscribe(state => {
    const features = state.selectedFeatures;
    const panel = state.panels.find(p => p.contentType === VARIANTS_PANEL);
    // (The classic layout is 3.2.0's: its SNP selection is the SNPs tab's own.)
    if (syncing || features === prevFeatures || variantsClassic()) { prevFeatures = features; return; }
    syncing = true;
    try {
      if (features !== prevFeatures && panel) {
        const next = ticksAfterFeatures(panel.variants as Ticks | undefined, prevFeatures, features);
        if (next) updateVariantsState(next);
      } else if (features !== prevFeatures) {
        // Variants closed (Codex r1 HIGH 5): what it restores on its next open follows the selection too.
        const from = prevFeatures;
        updateRememberedPanelFields(VARIANTS_PANEL, kept => {
          const v = kept.variants as Ticks | undefined;
          if (!v) return null;
          const next = ticksAfterFeatures(v, from, features);
          return next ? { ...kept, variants: { ...v, ...next } } : null;
        });
      }
    } finally {
      syncing = false;
      const after = useBrowserStore.getState();
      prevFeatures = after.selectedFeatures;
    }
  });
}
