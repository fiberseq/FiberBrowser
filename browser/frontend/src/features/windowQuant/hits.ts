/**
 * Quantify over selected hits (HUB_32 P6): bounds 'hits'. The hits are the one selection's features that have
 * coordinates (`selectedFeatures`, read when the card computes and stored in a kept card, so it is reproducible).
 *
 * How several intervals are quantified, kept additive so the single-interval path is untouched:
 * - every source is loaded once per hit, with that hit as its bounds (the same loaders, reads and seeds as a window);
 * - the per-hit data are merged (mergeHitData): each read-hit pair is one unit, as a meta-locus's read-site pairs.
 *   With two or more hits a unit's key carries its hit (`<read>\u0002<hit index>`; membership and the link back to
 *   the reads use the read). One hit keeps the read's own key, so one hit equals that window exactly (same units,
 *   same bootstrap draws). Option `hitUnion`: one unit per read over the union of the hits it covers;
 * - curve units (layers from the panel's profile pool) concatenate the hits' bin blocks: the value is the curve's
 *   mean over every hit's bins; max is the peak over them;
 * - all hits in view: the panel's reads (curve units, as a window). Any hit outside the view (another locus or
 *   chromosome): every hit reads a fresh seeded sample of its own locus (exact bp), so units never mix in a cell;
 * - footprint / NFR families count at the hits they overlap (their membership is read once, then given to each
 *   overlapping hit); per-molecule values (regularity) are per read, read once;
 * - the area statistic uses the hits' mean length; the flank and dataset baselines read the region (engine.ts).
 *
 * Python twin: services/window_quant.py merge_hit_data / selection_hits (same rules, golden-pinned).
 */
import type { FeatureRef } from '../../stores/featureStore';
import { featureKey, featureShortName } from '../../stores/featureStore';
import { HIT_SEP, type HitInfo } from './engine';
import type { BinnedUnit, MeasureData, MeasureDef } from './measures';
import { unitParts } from './measures';
import type { UnitSums } from './windowMaths';

export interface HitInterval extends HitInfo {}

export interface SelectionHits {
  /** The hits quantified (selection order, deduplicated, at most `cap`). */
  hits: HitInterval[];
  /** Selected features with coordinates, before the cap. */
  total: number;
  /** Selected features without a usable span (no coordinates, or zero width), left out. */
  noSpan: number;
}

/** The selected hits: features with a chromosome and a span, in selection order, each once (same feature key or the
 *  same interval), at most `cap`. */
export function selectionHits(refs: readonly FeatureRef[] | undefined, cap = Infinity): SelectionHits {
  const out: HitInterval[] = [];
  const seen = new Set<string>();
  let noSpan = 0;
  for (const r of refs ?? []) {
    const from = Number(r.start), to = Number(r.end);
    if (!r.chrom || !Number.isFinite(from) || !Number.isFinite(to) || !(to > from)) { noSpan++; continue; }
    const id = featureKey(r);
    const at = `${r.chrom}:${Math.round(from)}-${Math.round(to)}`;
    if (seen.has(id) || seen.has(at)) continue;
    seen.add(id); seen.add(at);
    let label = id;
    try { label = featureShortName(r) || r.label || r.id; } catch { label = r.label || r.id; }
    out.push({ id, label, chrom: r.chrom, from: Math.round(from), to: Math.round(to) });
  }
  return { hits: out.slice(0, Math.max(0, cap)), total: out.length, noSpan };
}

/** Whether every hit lies inside the view (then the panel's own reads answer them). */
export const hitsInView = (hits: readonly HitInterval[], view: { chrom: string; start: number; end: number }): boolean =>
  hits.every(h => h.chrom === view.chrom && h.from >= view.start && h.to <= view.end);

/**
 * Option `hitUnion`: the hits merged where they overlap (same chromosome), so a base inside two hits counts once.
 * Order-stable: a merged interval takes its first member's place, id and label; hits that overlap nothing are
 * returned as they are (no overlap: the same list).
 */
export function unionIntervals(hits: readonly HitInterval[]): HitInterval[] {
  const out: HitInterval[] = [];
  for (const h of hits) {
    // The merged intervals are disjoint, so h and those it overlaps form one contiguous interval.
    const idx = out.flatMap((o, i) => (o.chrom === h.chrom && h.from < o.to && h.to > o.from ? [i] : []));
    if (!idx.length) { out.push({ ...h }); continue; }
    const first = out[idx[0]];
    out[idx[0]] = { ...first, from: Math.min(h.from, ...idx.map(i => out[i].from)), to: Math.max(h.to, ...idx.map(i => out[i].to)) };
    for (const i of idx.slice(1).reverse()) out.splice(i, 1);
  }
  return out;
}

/** The intervals measured: the hits (each read-hit pair a unit), or with `union` their merged union. */
export const measuredHits = (hits: readonly HitInterval[], union: boolean): HitInterval[] => (union ? unionIntervals(hits) : [...hits]);

/** The bp the area statistic multiplies by: the hits' mean length. */
export const hitsBoundsBp = (hits: readonly HitInterval[]): number => (hits.length ? hits.reduce((a, h) => a + (h.to - h.from), 0) / hits.length : 0);

const hitKey = (key: string, i: number) => `${key}${HIT_SEP}${i}`;

/**
 * Merge per-hit data (one record per hit, in hit order) into one record per measure. `kinds`: measure id -> kind
 * (shares combine as member at any hit under hitUnion). `sameReads`: the hits read one pool (the view's): reads used
 * per dataset are the most of any hit; otherwise (a sample per hit) their sum.
 */
export function mergeHitData(parts: Array<Record<string, MeasureData>>, o: { union: boolean; sameReads: boolean; kinds: Record<string, MeasureDef['kind']> }): Record<string, MeasureData> {
  if (parts.length === 1) return parts[0];
  const ids = [...new Set(parts.flatMap(p => Object.keys(p)))];
  const out: Record<string, MeasureData> = {};
  for (const id of ids) {
    const ds = parts.map(p => p[id]).filter((d): d is MeasureData => !!d);
    const kind = o.kinds[id];
    const sampled: Record<string, { used: number }> = {};
    for (const d of ds) for (const [k, s] of Object.entries(d.sampled ?? {})) sampled[k] = { used: o.sameReads ? Math.max(sampled[k]?.used ?? 0, s.used) : (sampled[k]?.used ?? 0) + s.used };
    const m: MeasureData = { ...(ds.some(d => d.sampled) ? { sampled } : {}), ...(ds[0]?.readSource ? { readSource: ds[0].readSource } : {}) };
    if (ds.some(d => d.binned)) {
      const W: number[] = [];
      const units = new Map<string, BinnedUnit>();
      parts.forEach((p, i) => {
        const b = p[id]?.binned;
        if (!b) return;
        const off = W.length;
        for (const w of b.weights) W.push(w);
        for (const [key, u] of b.units) {
          if (!u.idx.length) continue;
          const idx = Int32Array.from(u.idx, x => x + off);
          const k = o.union ? key : hitKey(key, i);
          const prev = units.get(k);
          units.set(k, prev ? { idx: Int32Array.from([...prev.idx, ...idx]), sig: Float64Array.from([...prev.sig, ...u.sig]), cov: Float64Array.from([...prev.cov, ...u.cov]) }
            : { idx, sig: Float64Array.from(u.sig), cov: Float64Array.from(u.cov) });
        }
      });
      m.binned = { weights: Float64Array.from(W), units, binBp: ds.find(d => d.binned)!.binned!.binBp };
    }
    if (ds.some(d => d.units)) {
      const units = new Map<string, UnitSums>();
      parts.forEach((p, i) => {
        const u = p[id]?.units;
        if (!u) return;
        for (const [key, v] of u) {
          if (!(v[1] > 0)) continue;   // covers the view but not this hit: no unit here
          if (!o.union) { units.set(hitKey(key, i), v); continue; }
          const prev = units.get(key);
          if (!prev) { units.set(key, [...v] as UnitSums); continue; }
          if (kind === 'share') units.set(key, [Math.max(prev[0], v[0]), 1, 0, 0, Math.max(prev[4], v[4]), 1]);
          else if (kind === 'value') continue;
          else units.set(key, prev.map((x, j) => x + v[j]) as UnitSums);
        }
      });
      m.units = units;
    }
    if (ds.some(d => d.groupValues)) m.groupValues = ds.find(d => d.groupValues)!.groupValues;
    out[id] = m;
  }
  return out;
}

/** Measures loaded once (not per hit): families (their membership does not depend on the bounds; given to each hit
 *  they overlap) and per-molecule values. */
export const loadedOnce = (d: MeasureDef): boolean => !!d.span || d.kind === 'value' || d.kind === 'group';

/** Per-hit data of a measure loaded once: a family's units at each hit it overlaps on its own chromosome (none
 *  elsewhere: the same numbers on another chromosome are not an overlap); a per-read value at the first hit only (it is
 *  per read, not per hit). Python twin: window_quant.spread_once. */
export function spreadOnce(d: MeasureDef, data: MeasureData | undefined, hits: readonly HitInterval[]): Array<MeasureData | undefined> {
  if (!data) return hits.map(() => undefined);
  if (d.span) {
    const [a, b] = d.span;
    return hits.map(h => ((d.spanChrom === undefined || h.chrom === d.spanChrom) && h.to > a && h.from < b ? data : undefined));
  }
  return hits.map((_, i) => (i === 0 ? data : undefined));
}

/**
 * Load every measure over the hits and merge. `load(defs, patch)` is useWindowQuant's per-source loader with the
 * context patched (bounds; for a hit outside the view, its own locus as the view and a fresh sample).
 */
export async function loadOverHits(o: {
  hits: HitInterval[]; view: { chrom: string; start: number; end: number }; defs: MeasureDef[]; union: boolean;
  load: (defs: MeasureDef[], patch: { bounds: { from: number; to: number }; view?: { chrom: string; start: number; end: number }; readSource?: 'fetch' }) => Promise<Record<string, MeasureData>>;
  onProgress?: (done: number, total: number) => void; signal?: AbortSignal;
}): Promise<{ data: Record<string, MeasureData>; inView: boolean }> {
  const inView = hitsInView(o.hits, o.view);
  // Union: overlapping hits are measured once, as their merged interval (a base counts once).
  const hits = measuredHits(o.hits, o.union);
  const perHit = o.defs.filter(d => !loadedOnce(d)), once = o.defs.filter(loadedOnce);
  const onceData = once.length ? await o.load(once, { bounds: { from: o.view.start, to: o.view.end } }) : {};
  const parts: Array<Record<string, MeasureData>> = [];
  o.onProgress?.(0, hits.length);
  for (const [i, h] of hits.entries()) {
    if (o.signal?.aborted) break;
    const got = perHit.length ? await o.load(perHit, inView ? { bounds: { from: h.from, to: h.to } }
      : { bounds: { from: h.from, to: h.to }, view: { chrom: h.chrom, start: h.from, end: h.to }, readSource: 'fetch' }) : {};
    for (const d of once) { const x = spreadOnce(d, onceData[d.id], hits)[i]; if (x) got[d.id] = x; }
    parts.push(got);
    o.onProgress?.(i + 1, hits.length);
  }
  const kinds = Object.fromEntries(o.defs.map(d => [d.id, d.kind]));
  return { data: parts.length ? mergeHitData(parts, { union: o.union, sameReads: inView, kinds }) : {}, inView };
}

/** The read of a unit key (a read-hit unit's read). */
export const unitRead = (key: string): string => { const r = unitParts(key).read; const i = r.indexOf(HIT_SEP); return i < 0 ? r : r.slice(0, i); };

/** "3 selected hits (mean 120 bp), each read-hit pair a unit" for the header. */
export function hitsText(sel: { hits: HitInterval[]; total: number; noSpan: number }, o: { union: boolean; inView: boolean }): string {
  const n = sel.hits.length;
  const parts = [`${n.toLocaleString('en-US')} selected hit${n === 1 ? '' : 's'} (${n === 1 ? '' : 'mean '}${Math.round(hitsBoundsBp(sel.hits)).toLocaleString('en-US')} bp)`];
  if (sel.total > n) parts.push(`the first ${n.toLocaleString('en-US')} of ${sel.total.toLocaleString('en-US')} (cap in Options)`);
  if (sel.noSpan) parts.push(`${sel.noSpan} selected without a span left out`);
  parts.push(o.union ? 'each read once over the hits it covers' : 'each read-hit pair one unit');
  if (n > 1 && !o.inView) parts.push('hits outside the view: a fresh sample per hit, exact bp');
  return parts.join(', ');
}
