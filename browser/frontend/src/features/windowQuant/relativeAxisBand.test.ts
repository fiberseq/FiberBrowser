/** The metaprofiles' relative axis band (3.1.2): its own band under the plot, the row grows by it, and the numbers the
 *  headless figure engine draws too (tests/test_relative_axis_band.py checks the same ticks). */
import { describe, expect, it } from 'vitest';
import { normalizeAxisFrame, type AxisFrame } from './axisFrame';
import {
  metaprofileSlot, relativeAxisHeight, relativeAxisRowAnchor, relativeAxisTicks, RELATIVE_AXIS_ROW_H, RELATIVE_AXIS_ROW_MAX,
} from './relativeAxisBand';

const VIEW = { chrom: 'chr1', start: 1000, end: 2000 };
const rel = (patch: Partial<AxisFrame> = {}): AxisFrame => normalizeAxisFrame({ mode: 'relative', anchor: 'centre', ...patch });

describe('relative axis band', () => {
  it('the plot keeps its height, the band sits under it, the slot grows by the band: they never overlap', () => {
    for (const trackH of [24, 40, 120]) {
      for (const band of [0, RELATIVE_AXIS_ROW_H, 36]) {
        const s = metaprofileSlot(trackH, band);
        expect(s.plotTop).toBe(0);
        expect(s.plotHeight).toBe(trackH);
        expect(s.axisTop).toBe(s.plotTop + s.plotHeight);   // the band starts where the plot ends
        expect(s.total).toBe(trackH + band);
        expect(s.axisTop + s.axisHeight).toBe(s.total);
      }
    }
  });

  it('shown only on a relative axis with the ruler on, an anchor here, off a meta-locus', () => {
    expect(relativeAxisRowAnchor(normalizeAxisFrame({}), VIEW, [], false)).toBeNull();          // default: genome, no band
    expect(relativeAxisRowAnchor(rel(), VIEW, [], false)?.pos).toBe(1500);
    expect(relativeAxisRowAnchor(rel({ ruler: false }), VIEW, [], false)).toBeNull();
    expect(relativeAxisRowAnchor(rel(), VIEW, [], true)).toBeNull();
    expect(relativeAxisRowAnchor(rel({ anchor: 'tss' }), VIEW, [], false)).toBeNull();            // no gene here
  });

  it('the band height: a parameter, clamped; sessions keep their old shape', () => {
    expect(relativeAxisHeight(rel())).toBe(RELATIVE_AXIS_ROW_H);
    expect(relativeAxisHeight(rel({ rulerHeight: 30 }))).toBe(30);
    expect(relativeAxisHeight(rel({ rulerHeight: 400 }))).toBe(RELATIVE_AXIS_ROW_MAX);
    expect(normalizeAxisFrame({ mode: 'relative', anchor: 'centre' })).toEqual({ mode: 'relative', anchor: 'centre', gene: null, position: null });
    expect(normalizeAxisFrame({ mode: 'relative', ruler: false, rulerHeight: 31.4 })).toMatchObject({ ruler: false, rulerHeight: 31 });
  });

  it('the ticks (the headless twin draws the same)', () => {
    const a = relativeAxisRowAnchor(rel(), VIEW, [], false)!;
    const label = 'bp from the view centre';
    const ticks = relativeAxisTicks(VIEW, false, a, 1000, 0, { labelRight: 4 + label.length * 4.6 + 8 });
    expect(ticks.map(t => [+t.x.toFixed(2), t.label])).toEqual([
      [200, '-300'], [300, '-200'], [400, '-100'], [500, '0'], [600, '+100'], [700, '+200'], [800, '+300'], [900, '+400']]);
    // About one tick per 90 px or more: never crowded at a narrow width.
    const narrow = relativeAxisTicks(VIEW, false, a, 300, 0);
    for (let i = 1; i < narrow.length; i++) expect(narrow[i].x - narrow[i - 1].x).toBeGreaterThanOrEqual(60);
    // A minus-strand anchor, genome order: positive on the left.
    const m = { pos: 1500, strand: '-' as const, name: 'TSS of GM', axisLabel: '' };
    const labels = relativeAxisTicks(VIEW, false, m, 1000, 0).map(t => t.label);
    expect(labels[0].startsWith('+')).toBe(true);
    expect(labels[labels.length - 1].startsWith('-')).toBe(true);
  });
});
