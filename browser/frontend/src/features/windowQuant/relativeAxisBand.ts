/**
 * The metaprofiles' relative axis in the main view: a normal x-axis under each metaprofile plot (a hairline baseline
 * on the plot's bottom edge, short ticks down, 9px labels under them, as the genome ruler's font and colours). It has
 * its own band at the bottom of the metaprofile's slot: the slot grows by the band's height (AxisFrame.rulerHeight),
 * the plot keeps its own height and every track under it moves down; nothing is drawn over the curves or the fill. Shown when the x-axis is relative, `ruler` is on, the anchor resolves, and the view is not a
 * meta-locus (whose genome ruler is already relative). Pure layout maths here; RelativeAxisRow.tsx draws it.
 * Headless figures draw the same row (services/figure/tracks/relative_axis.py).
 */
import type { Gene } from '../../types';
import { axisTicks, isResolved, resolveAnchor, type AxisFrame, type ResolvedAnchor } from './axisFrame';

/** The band's default height, px (AxisFrame.rulerHeight; the figure engine uses the same). */
export const RELATIVE_AXIS_ROW_H = 20;
/** The band's height limits, px. */
export const RELATIVE_AXIS_ROW_MIN = 14;
export const RELATIVE_AXIS_ROW_MAX = 48;
/** Target spacing between ticks, px: about the genome ruler's density (at least 80 px between its ticks). */
export const RELATIVE_AXIS_TICK_PX = 90;
/** Ticks this close to either end of the plot are left out (the ruler's 30 px). */
export const RELATIVE_AXIS_EDGE_PX = 30;

/** The anchor the row draws, or null when there is no row (genome axis, ruler off, unresolved, meta-locus). */
export function relativeAxisRowAnchor(frame: AxisFrame | null | undefined, view: { chrom: string; start: number; end: number },
  genes: readonly Gene[], metaChrom: boolean): ResolvedAnchor | null {
  if (!frame || frame.mode !== 'relative' || frame.ruler === false || metaChrom) return null;
  const r = resolveAnchor(frame, { chrom: view.chrom, start: view.start, end: view.end, genes, meta: null });
  return isResolved(r) ? r : null;
}

/** The band's height for a frame (its rulerHeight, clamped; the default when unset). */
export const relativeAxisHeight = (frame: Pick<AxisFrame, 'rulerHeight'> | null | undefined): number =>
  Math.round(Math.max(RELATIVE_AXIS_ROW_MIN, Math.min(RELATIVE_AXIS_ROW_MAX, Number(frame?.rulerHeight) || RELATIVE_AXIS_ROW_H)));

/** Where the plot and the axis band sit in the metaprofile's slot: the plot on top at its own height, the band under
 *  it; the slot grows by the band. */
export function metaprofileSlot(trackHeight: number, axisHeight: number): { plotTop: number; plotHeight: number; axisTop: number; axisHeight: number; total: number } {
  const h = Math.max(0, axisHeight);
  return { plotTop: 0, plotHeight: trackHeight, axisTop: trackHeight, axisHeight: h, total: trackHeight + h };
}

/** The short label at the row's left ("bp from the TSS of GENE"). */
export const relativeAxisLabel = (a: ResolvedAnchor): string => `bp from the ${a.name}`;

/** The ticks the row draws: x in the row (the plot starts at `gutter`), the label, and whether it is the anchor. */
export function relativeAxisTicks(view: { start: number; end: number }, reversed: boolean, anchor: ResolvedAnchor, width: number, gutter: number,
  opts: { targetPx?: number; edgePx?: number; labelRight?: number } = {}): Array<{ x: number; label: string; zero: boolean; t: number }> {
  const plotW = Math.max(1, width - gutter);
  const edge = opts.edgePx ?? RELATIVE_AXIS_EDGE_PX;
  const out: Array<{ x: number; label: string; zero: boolean; t: number }> = [];
  for (const t of axisTicks(view, reversed, anchor, plotW, opts.targetPx ?? RELATIVE_AXIS_TICK_PX)) {
    const x = gutter + t.t * plotW;
    if (x < gutter + edge || x > width - edge) continue;
    // Never under the row's own label (as the genome ruler leaves its first tick out next to the locus).
    if (opts.labelRight != null && x - t.label.length * 2.6 < opts.labelRight) continue;
    out.push({ x, label: t.label, zero: t.value === 0, t: t.t });
  }
  return out;
}
