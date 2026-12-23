/**
 * Compare › Differential and Quantify (HUB_32 P5):
 * - registered in the Compare section with no classic entry (flag off: the 3.1.1 docked tabs stay), with parity rows;
 * - the Differential's spec: features default to the selection (classes with states), else all in view; stored with
 *   the session; Open in Hub / open_plot(type="differential") store it and open the tab (flag off: the reason);
 * - Plots' builder: no Differential type pill; a differential plot there is read-only and points at the hub.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { registerFeatureHub } from './register';
import { classicHubTabs, getHubTab, resolveHubTab } from './tabRegistry';
import { HUB_PARITY } from './hubParity';
import { asDifferential, defaultHubDiff, HUB_DIFF_FLAG_OFF, normalizeHubCompare, openDifferentialInHub, openQuantifyInHub } from './hubCompare';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { applyParitySettings } from '../../hooks/jupyterParityBridge';
import { Builder } from '../plots/PlotsWorkspace';
import { newPlot } from '../plots/plotModel';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

beforeAll(() => { registerFeatureHub(); });
beforeEach(() => {
  useWorkspaceStore.setState({ view: 'browser' });
  useBrowserStore.setState({ selectedFeatures: [], hubCompare: normalizeHubCompare(null) } as never);
  useBrowserStore.getState().setFeatureHub(h => ({ ui: { ...h.ui, tab: undefined } }));
});
afterEach(() => { setHubWorkspaceEnabled(false, false); });

const geometry = { kind: 'nuc-geometry', source: 'browser:nuc-geometry:p1', id: 'geometry:G1', chrom: 'chrT', start: 100, end: 900, label: 'G1',
  hubHit: { setId: 'browser:nuc-geometry:p1', hitId: 'geometry:G1', typeId: 'nuc.geometry', chrom: 'chrT', start: 100, end: 900, anchor: 500, hasStates: true } };

describe('registration', () => {
  it('Differential and Quantify are Compare tabs after Associate, with no classic entry and a parity row each', () => {
    const d = getHubTab('differential')!, q = getHubTab('quantify')!;
    expect([d.section, d.label, d.order, q.section, q.label, q.order]).toEqual(['compare', 'Differential', 30, 'compare', 'Quantify', 40]);
    expect(d.classic).toBeUndefined();
    expect(q.classic).toBeUndefined();
    expect(classicHubTabs().map(t => t.id)).toEqual(['sets', 'combos', 'assoc', 'overlay']);
    // Flag off a stored 'differential' shows the 3.1.1 default; on, the tab.
    expect(resolveHubTab('differential', { flag: false })).toBe('sets');
    expect(resolveHubTab('quantify', { flag: true })).toBe('quantify');
    expect(typeof d.metaLocus === 'object' && d.metaLocus.refuse).toMatch(/meta-locus/);
    expect(q.metaLocus).toBe('ok');
    expect(HUB_PARITY.differential.methods).toEqual(expect.arrayContaining(['run_differential', 'open_plot']));
    expect(HUB_PARITY.quantify.methods).toEqual(expect.arrayContaining(['quantify', 'set_quant_spec']));
    expect(HUB_PARITY.combos.twin).not.toMatch(/planned/);
    expect(HUB_PARITY.assoc.methods).toEqual(expect.arrayContaining(['run_association', 'get_association_runs']));
  });
});

describe("the Differential's spec", () => {
  it('defaults to the selection when it has classes with states, else all in view; always the current view, never pinned', () => {
    expect(defaultHubDiff().diff.features).toBe('all');
    useBrowserStore.setState({ selectedFeatures: [geometry] } as never);
    expect(defaultHubDiff().diff.features).toBe('hub-selection');
    const p = asDifferential({ ...newPlot({ type: 'metaprofile' }), groupBy: 'none', pinned: { chrom: 'chrT', start: 1, end: 2, genome: null }, where: 'bed' });
    expect([p.type, p.groupBy, p.where, p.pinned, p.compare]).toEqual(['differential', 'dataset', 'view', null, 'off']);
    expect(normalizeHubCompare({ diff: { type: 'heatmap', diff: { features: 'classes' } } }).diff?.diff.features).toBe('classes');
    expect(normalizeHubCompare('junk')).toEqual({ version: 1, diff: null });
  });

  it('Open in Hub stores the spec and opens the tab full window; flag off it says why and keeps the spec', () => {
    setHubWorkspaceEnabled(false, false);
    expect(openDifferentialInHub({ diff: { ...newPlot({ type: 'differential' }).diff, features: 'geometries' } })).toBe(HUB_DIFF_FLAG_OFF);
    expect(useBrowserStore.getState().hubCompare.diff?.diff.features).toBe('geometries');
    expect(useWorkspaceStore.getState().view).toBe('browser');
    setHubWorkspaceEnabled(true, false);
    expect(openDifferentialInHub()).toBeNull();
    expect(useWorkspaceStore.getState().view).toBe('hub');
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('differential');
    expect(openQuantifyInHub()).toBeNull();
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('quantify');
  });

  it('open_plot(type="differential") from a notebook opens the hub tab, not the Plots builder', () => {
    setHubWorkspaceEnabled(true, false);
    const before = useBrowserStore.getState().plotsWorkspace.current.id;
    applyParitySettings({ plot: { type: 'differential', groupBy: 'cluster', diff: { features: 'peaks' } } } as never);
    expect(useWorkspaceStore.getState().view).toBe('hub');
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('differential');
    expect(useBrowserStore.getState().hubCompare.diff).toMatchObject({ type: 'differential', groupBy: 'cluster', diff: { features: 'peaks' } });
    expect(useBrowserStore.getState().plotsWorkspace.current.id).toBe(before);
    // Any other type still opens Plots.
    applyParitySettings({ plot: { type: 'metaprofile' } } as never);
    expect(useWorkspaceStore.getState().view).toBe('plots');
  });
});

describe('Plots builder', () => {
  let host: HTMLDivElement, root: Root;
  beforeEach(() => { host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host); });
  afterEach(() => { act(() => root.unmount()); host.remove(); });

  it('has no Differential type pill (flag on or off)', async () => {
    for (const on of [false, true]) {
      setHubWorkspaceEnabled(on, false);
      await act(async () => root.render(<Builder plot={newPlot({ type: 'metaprofile' })} clustersLocus={null} />));
      expect(host.querySelector('[data-testid="plots-type-metaprofile"]')).toBeTruthy();
      expect(host.querySelector('[data-testid="plots-type-differential"]')).toBeNull();
    }
  });

  it('a differential plot (a kept card opened) is read-only there and says where it lives now', async () => {
    await act(async () => root.render(<Builder plot={newPlot({ type: 'differential' })} clustersLocus={null} />));
    expect(host.querySelector('[data-testid="plots-diff-builder-moved"]')?.textContent).toMatch(/Feature hub since 3\.2/);
    expect(host.querySelector('[data-testid="plots-diff-features"]')).toBeNull();
    expect(host.querySelector('[data-testid="plots-type-differential"]')).toBeNull();
  });
});
