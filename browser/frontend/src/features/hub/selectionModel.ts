/**
 * One selection (HUB_32 P2): the browser store's `selectedFeatures` (FeatureRef[], class-select's model) is the only
 * selection. The feature hub's selection (`featureHub.selected`, HubSelected[]) is a view derived from it, kept in the
 * store as a mirror (hubSelectionStore.ts) and written into sessions for 3.1.x readers (dual-write, migration.ts).
 *
 * - A hub row writes refs (`entryRefs`): a hit backed by legacy refs (a Find classes family, an NFR region or variant,
 *   without its own stateSpec) writes those refs, the identity a right-click on its class track gives; any other hit
 *   writes one ref of its type's kind, carrying the entry (`hubHit`).
 * - The derived view (`deriveHubSelection`) turns refs back into entries: a ref's own `hubHit`; legacy refs through
 *   the entries the hub wrote for them (a runtime cache, seeded from a session's saved hub selection), else the
 *   provider identity (`browser:<kind>:<source>`, the ids the browser providers give).
 * - Hits without per-read states stay selected but are not combinable: the toolbar's Cluster, Sort and Filter and the
 *   class-select actions leave them out, as they do a class that is not here (`refCombinable`).
 *
 * Pure: no store import (migration.ts and hubState.ts use it while the store is being built).
 */
import {
  featureHasStates, featureKey, featureKindDef, hubSpanOf, normalizeFeatureRefs, registerFeatureKind, type FeatureRef,
} from '../../stores/featureStore';
import { kindOfType, typeOfKind } from './kinds';
import type { HubSelected } from './hubState';
import type { FeatureTypeDecl } from './types';

// ---------------------------------------------------------------- kinds of hub types
/** Register the selection kind of a hub type once (scan types the build has no kind for yet). */
export function ensureHubKind(type: Pick<FeatureTypeDecl, 'typeId' | 'module' | 'zeroWidth'> & Partial<FeatureTypeDecl>): string {
  const kind = kindOfType(type.typeId);
  if (!featureKindDef(kind)) {
    registerFeatureKind({
      kind, typeId: type.typeId, layerLabel: 'scan states', stateNote: type.stateRule || undefined,
      zeroWidth: type.zeroWidth || undefined,
      shortName: f => f.label || f.id.split(':').slice(-2, -1)[0] || f.id,
      regionMode: () => (type.module === 'fp' ? 'tf' : 'accessibility'),
    });
  }
  return kind;
}

/** The kind of a type known only by its id (a saved selection entry). */
export function ensureKindOfTypeId(typeId: string): string {
  return ensureHubKind({ typeId, module: typeId.split('.')[0], zeroWidth: true });
}

// ---------------------------------------------------------------- entry -> refs
/** Whether an entry is written as its legacy refs (the class-track identity) rather than a ref of its own. */
export const writesLegacyRefs = (h: HubSelected): boolean => Boolean(h.legacyRefs?.length && !h.stateSpec);

/** The refs a hub selection entry puts in `selectedFeatures`. */
export function entryRefs(h: HubSelected): FeatureRef[] {
  if (writesLegacyRefs(h)) return h.legacyRefs!.map(r => ({ ...r }));
  const kind = h.typeId ? ensureKindOfTypeId(h.typeId) : kindOfType(h.typeId);
  return [{ hubHit: h, kind, source: h.setId, id: h.hitId, chrom: h.chrom, start: h.start, end: h.end,
    ...(h.label ? { label: h.label } : {}) } as FeatureRef];
}

// ---------------------------------------------------------------- refs -> entries
/** The entries the hub wrote for legacy refs (featureKey -> entry): scores, values, provenance and the hub ids of
 * hits that are not the browser providers' own. Bounded; a miss falls back to the provider identity. */
const written = new Map<string, HubSelected>();
const MAX_WRITTEN = 4000;

export function rememberEntries(entries: readonly HubSelected[]): void {
  for (const h of entries) {
    if (!writesLegacyRefs(h)) continue;
    for (const r of h.legacyRefs!) {
      const k = featureKey(r);
      written.delete(k);
      written.set(k, h);
    }
  }
  while (written.size > MAX_WRITTEN) written.delete(written.keys().next().value as string);
}

/** Tests: forget the remembered entries. */
export function forgetEntries(): void { written.clear(); }

/** Per-read states of a legacy ref: kinds with toolbar actions of their own (SVs) have none here. */
const legacyHasStates = (r: FeatureRef) => !featureKindDef(r.kind)?.actions;

/** The provider identity of a legacy ref (null: a kind with no hub type, or no coordinates). */
function providerEntry(ref: FeatureRef): HubSelected | null {
  const span = hubSpanOf(ref), typeId = typeOfKind(ref.kind) ?? featureKindDef(ref.kind)?.typeId;
  if (!span || !ref.chrom || !typeId) return null;
  const setId = ref.kind === 'sv' ? 'browser:sv' : `browser:${ref.kind}:${ref.source}`;
  return { setId, hitId: ref.kind === 'sv' ? `sv:${ref.chrom}:${ref.id}` : `${ref.kind}:${ref.source}:${ref.id}`,
    typeId, chrom: ref.chrom, start: span.start, end: span.end, anchor: Math.floor((span.start + span.end) / 2),
    legacyRefs: [ref], hasStates: legacyHasStates(ref),
    ...(ref.datasetId ? { datasets: [ref.datasetId] } : {}), ...(ref.label ? { label: ref.label } : {}) };
}

export const entryKey = (h: Pick<HubSelected, 'setId' | 'hitId'>): string => `${h.setId}|${h.hitId}`;

/** The hub selection a list of refs stands for, in selection order (one entry per hit). */
export function deriveHubSelection(refs: readonly FeatureRef[]): HubSelected[] {
  const out: HubSelected[] = [];
  const at = new Map<string, number>();
  // Legacy refs grouped under their entry: which of its refs are selected.
  const picked = new Map<string, { base: HubSelected; refs: FeatureRef[]; remembered: boolean }>();
  for (const r of refs) {
    if (r.hubHit) {
      const k = entryKey(r.hubHit);
      if (!at.has(k)) { at.set(k, out.length); out.push(r.hubHit); }
      continue;
    }
    const remembered = written.get(featureKey(r));
    const usable = remembered?.legacyRefs?.some(x => featureKey(x) === featureKey(r)) ? remembered : null;
    const base = usable ?? providerEntry(r);
    if (!base) continue;
    const k = entryKey(base);
    const cur = picked.get(k);
    if (cur) { cur.refs.push(r); continue; }
    picked.set(k, { base, refs: [r], remembered: Boolean(usable) });
    at.set(k, out.length);
    out.push(base);
  }
  for (const [k, p] of picked) {
    const i = at.get(k)!;
    if (p.remembered) {
      const all = p.base.legacyRefs!;
      const keys = new Set(p.refs.map(featureKey));
      if (all.length === keys.size && all.every(x => keys.has(featureKey(x)))) continue;   // the whole entry: as written
      const refsNow = all.filter(x => keys.has(featureKey(x)));
      const ds = refsNow.map(x => x.datasetId).filter((d): d is string => Boolean(d));
      out[i] = { ...p.base, legacyRefs: refsNow, ...(ds.length === refsNow.length && p.base.datasets ? { datasets: p.base.datasets.filter(d => ds.includes(d)) } : {}) };
    } else if (p.refs.length > 1) {
      const ds = [...new Set(p.refs.map(x => x.datasetId).filter((d): d is string => Boolean(d)))];
      out[i] = { ...p.base, legacyRefs: p.refs, hasStates: p.refs.every(legacyHasStates), ...(ds.length ? { datasets: ds } : {}) };
    }
  }
  return out;
}

const memo = new WeakMap<readonly FeatureRef[], HubSelected[]>();
const NONE: HubSelected[] = [];

/** `deriveHubSelection`, memoised on the array (the same array while the selection is unchanged). */
export function hubSelectionOf(refs: readonly FeatureRef[] | undefined): HubSelected[] {
  if (!refs?.length) return NONE;
  let out = memo.get(refs);
  if (!out) { out = deriveHubSelection(refs); memo.set(refs, out); }
  return out;
}

/** Whether a ref stands for a hub entry (a hub row can replace it); refs of kinds without a hub type are kept. */
export const refInHub = (r: FeatureRef): boolean => Boolean(r.hubHit) || providerEntry(r) !== null;

/**
 * `selectedFeatures` after the hub selection becomes `entries`: refs that stand for no hub entry stay; refs of the
 * entries replace the rest (a ref already selected keeps its place and takes the entry's newer form).
 */
export function selectionWithEntries(current: readonly FeatureRef[], entries: readonly HubSelected[]): FeatureRef[] {
  rememberEntries(entries);
  const next = new Map<string, FeatureRef>();
  for (const h of entries) for (const r of entryRefs(h)) if (!next.has(featureKey(r))) next.set(featureKey(r), r);
  const out: FeatureRef[] = [];
  const placed = new Set<string>();
  for (const r of current) {
    const k = featureKey(r);
    if (next.has(k)) { out.push(next.get(k)!); placed.add(k); } else if (!refInHub(r)) out.push(r);
  }
  for (const [k, r] of next) if (!placed.has(k)) out.push(r);
  return out;
}

// ---------------------------------------------------------------- combinable
/** Combinable: not a hub hit selected without per-read states (a Difference, a graph bubble). Those stay selected
 * and shown ("selected, not combinable") but Cluster, Sort, Filter and Combinations leave them out, as they do a
 * class that is not here (featureStore.featureHere). */
export const refCombinable = (r: FeatureRef): boolean => featureHasStates(r);

/** Whether the hub outlines a selected entry over the reads: not when a track already marks it (a class picked in
 * its track, a Find classes family or NFR written as its legacy refs, a geometry), only hub-only hits. */
export function hubOutlinesEntry(h: HubSelected): boolean {
  if (writesLegacyRefs(h)) return false;
  return !featureKindDef(kindOfType(h.typeId))?.drawsSelection;
}

export const NOT_COMBINABLE_NOTE = 'selected, not combinable: no per-read states';

// ---------------------------------------------------------------- sessions
/**
 * A saved frontend state's selection: `selectedFeatures` wins; when it is empty and the saved hub selection is not
 * (a 3.0.x or 3.1.0 session, an old snapshot), the hub selection is converted. Saved hub entries are remembered
 * either way (their scores and hub ids). Returns the refs to restore, or null when nothing changes.
 */
export function convertSavedSelection(saved: Record<string, unknown>, hubSelected: readonly HubSelected[]): FeatureRef[] | null {
  rememberEntries(hubSelected);
  const own = Array.isArray(saved.selectedFeatures) ? saved.selectedFeatures : [];
  if (own.length || !hubSelected.length) return null;
  for (const h of hubSelected) if (h.typeId && !writesLegacyRefs(h)) ensureKindOfTypeId(h.typeId);
  return normalizeFeatureRefs(selectionWithEntries([], hubSelected));
}
