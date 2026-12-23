/**
 * Several windows, "one for each feature": the windows a quantification computes over and the boxes the metaprofiles
 * draw, from one rule so a box always shows exactly the span its bars use.
 *
 * - Named windows (the store's `windows`): each with a span (genome bp, or relative to the axis anchor), a statistic
 *   (mean, sum, max), a colour, and the measures it quantifies (none listed: every picked measure that has no window
 *   of its own).
 * - A footprint or NFR family picked as a measure and not listed in a named window gets its own window, its family's
 *   span (spec.familyWindows 'own', the default), so each feature gets its own box.
 * With no named window and no family of its own, a quantification has one implicit window (the bounds), as before.
 */
import { useMemo } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { FAMILY_KINDS, familyHits, familyMeasureId, isFamilySource } from '../hub/familySources';
import { effectiveBounds, nextWindowColor, statOfWindow, windowSpanText, type NamedWindow, type QuantSpec, type QuantWindow, type WindowStat } from './spec';
import type { WindowInfo } from './engine';
import { useAxisAnchor } from './AxisControls';

export interface EffectiveWindow {
  id: string;
  name: string;
  color: string;
  stat: WindowStat;
  span: QuantWindow;
  /** Measure ids it quantifies. */
  measures: string[];
  /** A family's own window (its family span), not a named one. */
  auto?: boolean;
}

const finiteSpan = (w: QuantWindow) => Number.isFinite(w.from) && Number.isFinite(w.to) && w.to > w.from;

/** The windows of a quantification (empty: the single implicit window, the bounds). */
export function effectiveWindows(o: {
  named: readonly NamedWindow[]; measureIds: readonly string[]; spec: Pick<QuantSpec, 'bounds' | 'familyWindows'>;
  /** A family measure's span and label (null: not a family, or no span here). */
  familySpan: (id: string) => { label: string; from: number; to: number; chrom: string } | null;
}): EffectiveWindow[] {
  if (o.spec.bounds !== 'window') return [];
  const named = o.named.filter(finiteSpan);
  const listed = new Set(named.flatMap(w => w.measures));
  const own = o.spec.familyWindows === 'own' ? o.measureIds.filter(id => isFamilySource(id) && !listed.has(id) && o.familySpan(id)) : [];
  const ownSet = new Set(own);
  const out: EffectiveWindow[] = [];
  for (const w of named) {
    const measures = w.measures.length ? w.measures.filter(id => o.measureIds.includes(id)) : o.measureIds.filter(id => !ownSet.has(id));
    if (measures.length) out.push({ id: w.id, name: w.name, color: w.color, stat: w.stat, span: { chrom: w.chrom, from: w.from, to: w.to, ...(w.relative ? { relative: true } : {}) }, measures });
  }
  const used = named.map(w => w.color);
  for (const id of own) {
    const f = o.familySpan(id)!;
    const color = nextWindowColor(used);
    used.push(color);
    out.push({ id: `fam-${out.length}`, name: f.label, color, stat: 'mean', span: { chrom: f.chrom, from: f.from, to: f.to }, measures: [id], auto: true });
  }
  return out;
}

/**
 * Whether a quantification runs per window (one result entry per window × measure): several windows, a family's own
 * window, a statistic other than the mean, or measures assigned to a window. One plain window (every measure, mean)
 * reads as the single bounds. The headless twin is window_quant.py windows_multi (window_dispatch.json).
 */
export const windowsMulti = (wins: readonly EffectiveWindow[], named: readonly NamedWindow[]): boolean =>
  wins.length > 1 || wins.some(w => w.auto || w.stat !== 'mean' || !!named.find(n => n.id === w.id)?.measures.length);

/** A window as a result carries it (the bounds as computed, genome bp; its span in the words it was set in). */
export function windowInfo(w: EffectiveWindow, bounds: { from: number; to: number }): WindowInfo {
  return { id: w.id, name: w.name, color: w.color, stat: w.stat, from: bounds.from, to: bounds.to, span: w.span.relative ? windowSpanText(w.span) : '', ...(w.auto ? { auto: true } : {}) };
}

/** The spec a window computes with (its statistic). */
export const specForWindow = (spec: QuantSpec, w: EffectiveWindow): QuantSpec => ({ ...spec, stat: statOfWindow(w.stat) });

/** A family measure's span and label in the view (hub sets with per-read states). */
export function familySpanIn(state: Parameters<typeof familyHits>[0], view: { chrom: string; start: number; end: number; genome?: string | null }) {
  const hits = FAMILY_KINDS.flatMap(k => familyHits(state, view, k.typeIds));
  const by = new Map(hits.map(h => [familyMeasureId(h), h]));
  return (id: string) => {
    const h = by.get(id);
    return h ? { label: h.label ?? h.hitId, from: h.start, to: h.end, chrom: view.chrom } : null;
  };
}

export interface WindowBox { id: string; name: string; color: string; stat: WindowStat; from: number; to: number; active: boolean; auto: boolean; label: string }

/** The boxes the metaprofiles draw for a view: every effective window that resolves here, in genome bp. */
export function useWindowBoxes(view: { chrom: string; start: number; end: number; genome?: string | null }): WindowBox[] {
  const wq = useBrowserStore(s => s.windowQuant);
  const hub = useBrowserStore(s => s.featureHub);
  const { anchor } = useAxisAnchor(view);
  return useMemo(() => {
    if (!wq) return [];
    const spec = wq.spec;
    const fam = familySpanIn(useBrowserStore.getState(), view);
    const measureIds = spec.measures;
    let wins = effectiveWindows({ named: wq.windows, measureIds, spec, familySpan: fam });
    // Before any measure is picked, a named window still shows its box (it applies to the active layers).
    if (!wins.length && spec.bounds === 'window') wins = wq.windows.filter(finiteSpan).map(w => ({ id: w.id, name: w.name, color: w.color, stat: w.stat, span: w, measures: [] }));
    else for (const w of wq.windows.filter(finiteSpan)) if (!wins.some(x => x.id === w.id)) wins.push({ id: w.id, name: w.name, color: w.color, stat: w.stat, span: w, measures: [] });
    const out: WindowBox[] = [];
    for (const w of wins) {
      const b = effectiveBounds({ bounds: 'window' }, w.span, view, anchor);
      if (b.windowMissing) continue;
      const span = w.span.relative ? windowSpanText(w.span) : `${(b.to - b.from).toLocaleString('en-US')} bp`;
      out.push({ id: w.id, name: w.name, color: w.color, stat: w.stat, from: b.from, to: b.to, active: w.id === wq.activeWindowId, auto: !!w.auto,
        label: `${w.name} · ${span}${w.stat !== 'mean' ? ` · ${w.stat}` : ''}` });
    }
    return out;
  }, [wq, hub, anchor, view.chrom, view.start, view.end]);   // eslint-disable-line react-hooks/exhaustive-deps
}
