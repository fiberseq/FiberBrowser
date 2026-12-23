/**
 * Compare › Differential: Keep applies only to the current, successful result. A settings change or a failed run
 * disables it until the new request's result lands; a threshold-only change (no new request) keeps it.
 */
import '../testSetup';
import { act, useLayoutEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// The stub plot reports its request key the way DifferentialPlot does: the request fields, not the call thresholds.
const plotProps: { current: any } = { current: null };
const status: { error: Set<string>; done: Set<string> } = { error: new Set(), done: new Set() };
const keyOf = (plot: any) => JSON.stringify([plot.diff.features, plot.groupBy, plot.diff.test, plot.diff.minReads]);
vi.mock('../plots/DifferentialPlot', () => ({ DifferentialPlot: (p: any) => {
  plotProps.current = p;
  const k = keyOf(p.plot);
  const state = status.error.has(k) ? 'error' : status.done.has(k) ? 'current' : 'updating';
  useLayoutEffect(() => { p.onFreshness?.({ state, requestKey: k }); }, [state, k]);   // eslint-disable-line react-hooks/exhaustive-deps
  return <div data-testid="diff-plot-stub" />;
} }));

const recordResult = vi.fn((_: any) => ({ entry: { id: 'g1' } }));
vi.mock('../plots/galleryActions', async orig => ({ ...(await orig<any>()), recordResult: (a: any) => recordResult(a), keepPlotEntry: () => ({ id: 'g1' }) }));
vi.mock('../plots/diffCharts', async orig => ({ ...(await orig<any>()), diffThumbnail: (_rows: unknown, q: number, d: number) => `thumb:${q}:${d}` }));

import { useBrowserStore } from '../../stores/browserStore';
import { DifferentialHubTab } from './compareTabBodies';
import { normalizeHubCompare } from './hubCompare';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root; let host: HTMLDivElement;
const rerender = () => act(() => root.render(<DifferentialHubTab width={900} />));
/** The current request finishes: it is reported once, and becomes current. */
const land = () => {
  const k = keyOf(plotProps.current.plot);
  status.done.add(k);
  act(() => { plotProps.current.onResult({ plot: plotProps.current.plot, thumb: '', entry: { key: k, locus: null, test: 'fisher', density: null, seeded: false,
    groups: { A: { label: 'A', datasets: ['dsA'] }, B: { label: 'B', datasets: ['dsB'] } }, rows: [{ key: 'f1', testable: true }] } }); });
  rerender();
};
const fail = () => { status.error.add(keyOf(plotProps.current.plot)); rerender(); };
const keep = () => host.querySelector('[data-testid="hub-diff-keep"]') as HTMLButtonElement;
const pill = (id: string) => host.querySelector(`[data-testid="${id}"]`) as HTMLButtonElement;

beforeEach(() => {
  status.error.clear(); status.done.clear();
  useBrowserStore.setState({ selectedFeatures: [], hubCompare: normalizeHubCompare(null), datasets: [] } as never);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
  rerender();
});
afterEach(() => { act(() => root.unmount()); host.remove(); });

const otherFeatures = () => host.querySelector('[data-testid^="hub-diff-features-"]:not([aria-pressed="true"])') as HTMLButtonElement;

describe('Compare › Differential Keep', () => {
  it('enabled for the current result only; a settings change disables it until its result lands', () => {
    expect(keep().disabled).toBe(true);
    land();
    expect(keep().disabled).toBe(false);
    const first = host.querySelector('[data-testid^="hub-diff-features-"][aria-pressed="true"]')!.getAttribute('data-testid')!;
    act(() => { otherFeatures().click(); });
    expect(keep().disabled).toBe(true);
    land();
    expect(keep().disabled).toBe(false);
    // Back to the earlier settings: their result is current again (the plot does not report it twice).
    act(() => { pill(first).click(); });
    expect(keep().disabled).toBe(false);
  });

  it('a failed run disables Keep for the previous result', () => {
    land();
    act(() => { otherFeatures().click(); });
    fail();
    expect(keep().disabled).toBe(true);
  });

  it('a threshold-only change (no new request) leaves Keep on for the current result', () => {
    land();
    act(() => { plotProps.current.onChange({ diff: { qMax: 0.01, deltaMin: 0.2 } }); });
    expect(useBrowserStore.getState().hubCompare?.diff?.diff.qMax).toBe(0.01);
    expect(keep().disabled).toBe(false);
  });

  it('Keep after a threshold-only edit saves the current plot spec and a thumbnail drawn at its thresholds', () => {
    land();
    act(() => { plotProps.current.onChange({ diff: { qMax: 0.01, deltaMin: 0.2 } }); });
    recordResult.mockClear();
    act(() => { keep().click(); });
    expect(recordResult).toHaveBeenCalledTimes(1);
    const arg = recordResult.mock.calls[0][0];
    expect(arg.plot.diff.qMax).toBe(0.01);
    expect(arg.plot.diff.deltaMin).toBe(0.2);
    expect(arg.thumb).toBe('thumb:0.01:0.2');
  });
});
