/**
 * Why a selected class or variant has no state in a dataset (the hub's Combinations: "not available" there), named for
 * what the feature is and by its real reason. A missing call is real data variation (or a step not run there), never
 * an error, and the words say which:
 *
 * - a footprint class: a class of another dataset's Find classes run;
 * - a SNP: scanned there and not called ("not called in this dataset"), called there as that dataset's own SNP, or
 *   that dataset not scanned at the site ("not scanned in this dataset");
 * - an SV: its dataset's SV row read here and no such SV called ("not called"), or that row not read ("not read");
 * - a lift difference: a difference of another dataset's lifted assembly (or the dataset is not lifted);
 * - a graph insertion: no carriers read on the graph for that dataset;
 * - any other kind: not found in that dataset's results.
 *
 * Kinds whose reason needs their feature's own stores (the Variants scans, the SV row) register a resolver
 * (`registerUnavailableReason`); without one, the kind's plain wording stands.
 */
import { featureKindDef, type FeatureRef } from '../../stores/featureStore';
import { kindOfType } from '../hub/kinds';
import type { ClassColumn } from './model';

export interface UnavailableReason {
  /** A stable code (the prevalence cell's data-reason, tests). */
  code: 'other_dataset_class' | 'not_called' | 'own_hit' | 'not_scanned' | 'not_read' | 'not_lifted' | 'other_assembly' | 'not_on_graph' | 'not_found';
  /** The cell's few words ("not scanned"). */
  short: string;
  /** The line's words ("not scanned in this dataset: Find › SNPs scans its view"). */
  text: string;
}

export type UnavailableResolver = (ref: FeatureRef, datasetId: string) => UnavailableReason | null;

const resolvers = new Map<string, UnavailableResolver>();

/** A kind's reason resolver (the Variants feature registers its SNPs' and SVs'). */
export function registerUnavailableReason(kind: string, fn: UnavailableResolver | null): void {
  if (fn) resolvers.set(kind, fn); else resolvers.delete(kind);
}

export const UNAVAILABLE: Record<UnavailableReason['code'], UnavailableReason> = {
  other_dataset_class: { code: 'other_dataset_class', short: 'other dataset\'s class', text: 'a footprint class found in another dataset\'s Find classes run' },
  not_called: { code: 'not_called', short: 'not called', text: 'not called in this dataset' },
  own_hit: { code: 'own_hit', short: 'its own SNP', text: 'called in this dataset as its own SNP (select that one too to count it here)' },
  not_scanned: { code: 'not_scanned', short: 'not scanned', text: 'not scanned in this dataset (Find › SNPs scans its view)' },
  not_read: { code: 'not_read', short: 'not read', text: 'its SV row is not read in this dataset here (a read panel of it in view reads it)' },
  not_lifted: { code: 'not_lifted', short: 'not lifted', text: 'a lift difference; this dataset is not lifted' },
  other_assembly: { code: 'other_assembly', short: 'not called', text: 'not called in this dataset (a difference of another dataset\'s lifted assembly)' },
  not_on_graph: { code: 'not_on_graph', short: 'not on the graph', text: 'no carriers read on the graph for this dataset' },
  not_found: { code: 'not_found', short: 'not found', text: 'not found in this dataset\'s results' },
};

/** The kind a column is of (a hub hit's type, else the ref's kind). */
function kindOf(ref: FeatureRef): string {
  const typeId = (ref.hubHit as { typeId?: string } | undefined)?.typeId;
  return typeId ? kindOfType(typeId) : ref.kind;
}

/** Why `column` has no state in `datasetId`. */
export function unavailableReason(column: Pick<ClassColumn, 'kind' | 'refs'>, datasetId: string, isLifted?: (datasetId: string) => boolean): UnavailableReason {
  const ref = column.refs[0];
  const kind = ref ? kindOf(ref) : column.kind;
  const own = ref ? resolvers.get(kind)?.(ref, datasetId) : null;
  if (own) return own;
  if (kind === 'fp-class') return UNAVAILABLE.other_dataset_class;
  if (kind === 'var-snp') return UNAVAILABLE.not_scanned;
  if (kind === 'sv') return UNAVAILABLE.not_called;
  if (kind === 'var-diff') return isLifted && !isLifted(datasetId) ? UNAVAILABLE.not_lifted : UNAVAILABLE.other_assembly;
  if (kind === 'graph-bubble') return UNAVAILABLE.not_on_graph;
  // A per-dataset kind of a pack (a run's class of another dataset) reads as that.
  if (featureKindDef(kind)?.perDataset) return { ...UNAVAILABLE.not_found, text: 'found in another dataset\'s run, not in this one' };
  return UNAVAILABLE.not_found;
}
