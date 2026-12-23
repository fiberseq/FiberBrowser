import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../plugins/builtinPanels';
import { useBrowserStore } from '../../stores/browserStore';
import { usePanelLauncherStore, PANEL_LAUNCHER_STORAGE_KEY } from '../../stores/panelLauncherStore';
import { useDrawerTabsStore } from '../../stores/drawerTabsStore';
import { SidebarIconStrip } from './SidebarIconStrip';
import { Sidebar } from './Sidebar';
import { PanelLauncherSettings, PANEL_LAUNCHER_SETTINGS } from './sidebar/view/PanelLauncherSettings';
import { allSettings } from '../../utils/settingsRegistry';
import { railTileColor, whiteContrast } from '../../utils/railTileColor';
import { getAllAnalysisPanels } from '../../plugins/registry';
import { HIDDEN_PANELS } from '../tracks/AnalysisStrip';
import { useRailFoldStore } from '../../stores/railFoldStore';
import { RAIL_FOLDS_STORAGE_KEY } from '../../plugins/railGroups';
import { railLaunchers } from './PanelRail';
import { getGroupedAnalysisPanels } from '../../plugins/registry';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const datasetPanel = (id: string, collapsed = false) => ({
  id, contentType: 'dataset', datasetId: `ds-${id}`, subTracks: [], collapsed, linkGroup: null, layoutRow: 0,
});

describe('analysis panel launchers in the sidebar rail', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    localStorage.clear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    useBrowserStore.setState({
      panels: [datasetPanel('p1')],
      datasets: [{ id: 'ds-p1', label: 'napa_ddda', color: '#2563eb' }, { id: 'ds-p2', label: 'second_run', color: '#dc2626' }],
      hiddenStripPanels: new Set(),
      analysisStripCollapsed: false,
      sidebarOpen: false,
      publicMode: false,
    } as never);
    usePanelLauncherStore.setState({ mode: 'rail', coachSeen: true });
    useDrawerTabsStore.setState({ hidden: {}, active: {}, inDrawer: [] });
    useRailFoldStore.setState({ folds: {}, autoFold: true });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    usePanelLauncherStore.setState({ mode: 'strip' });
  });

  const q = (sel: string) => container.querySelector(sel) as HTMLElement | null;
  const tiles = () => Array.from(container.querySelectorAll<HTMLButtonElement>('[data-rail-tile]'));

  it('strip mode: the rail has only the single Settings gear icon', async () => {
    usePanelLauncherStore.setState({ mode: 'strip' });
    await act(async () => { root.render(<SidebarIconStrip />); });
    expect(q('[data-testid="panel-rail"]')).toBeNull();
    expect(q('[data-testid="settings-rail-toggle"]')).not.toBeNull();
  });

  it('rail mode: one tile per strip panel, under the Settings gear icon, named for screen readers', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const rail = q('[data-testid="panel-rail"]')!;
    expect(rail).not.toBeNull();
    // Below the Settings gear icon in the rail.
    const settings = q('[data-testid="settings-rail-toggle"]')!;
    expect(settings.compareDocumentPosition(rail) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // At 900 px Reads, Data, View and Tools start folded; unfolded, every tile shows.
    for (const g of ['reads', 'data', 'view', 'tools']) expect(q(`[data-testid="panel-rail-group-${g}-strip"]`)).not.toBeNull();
    await act(async () => { for (const g of ['reads', 'data', 'view', 'tools'] as const) useRailFoldStore.getState().setFolded(g, false); });
    const labels = tiles().map(t => t.getAttribute('aria-label'));
    for (const name of ['Clusters', 'Footprints', 'Transcription', 'Read Stats', 'Tracks', 'Labeling', 'Rules', 'Layout', 'Regions', 'Library', 'Primers']) {
      expect(labels).toContain(name);
    }
    // Tutorial is help: no tile (the Help menu, the ⋮ menu and ⌘K open it).
    expect(labels).not.toContain('Tutorial');
    // Co-accessibility moved into Plots (3.1.0): no tile.
    expect(labels).not.toContain('Co-accessibility');
    // Compatibility-only panels and Contacts without a contact map stay out (as in the strip).
    expect(labels).not.toContain('Peak Detection');
    expect(labels).not.toContain('Contacts');
    // Each tile carries its panel's colour (shaded for the white icon) and no native title (the rail's own tooltip).
    const clusters = q('[data-testid="panel-rail-cluster-detail"]')!;
    expect(clusters.style.getPropertyValue('--tile-ring')).toBe('#0891b2');
    expect(clusters.style.getPropertyValue('--tile')).toBe(railTileColor('#0891b2'));
    expect(clusters.hasAttribute('title')).toBe(false);
  });

  it('puts the Library right after Tracks', async () => {
    useRailFoldStore.setState({ folds: { data: false, view: false, tools: false } });
    await act(async () => { root.render(<SidebarIconStrip />); });
    const keys = tiles().map(t => t.getAttribute('data-panel-launcher'));
    expect(keys[keys.indexOf('track-browser') + 1]).toBe('library');
    // Tracks hidden: the Library still heads the Data group.
    await act(async () => { useBrowserStore.setState({ hiddenStripPanels: new Set(['track-browser']) } as never); });
    const after = tiles().map(t => t.getAttribute('data-panel-launcher'));
    expect(after).toContain('library');
    expect(after.indexOf('library')).toBe(after.indexOf('circular-genome') - 1);
  });

  it('a tile toggles its panel like the strip chip: opens, shows as pressed, closes', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const tile = () => q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement;
    expect(tile().getAttribute('aria-pressed')).toBe('false');
    await act(async () => { tile().click(); });
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'cluster-detail')).toBe(true);
    expect(tile().getAttribute('aria-pressed')).toBe('true');
    await act(async () => { tile().click(); });
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'cluster-detail')).toBe(false);
    expect(tile().getAttribute('aria-pressed')).toBe('false');
  });

  it('a panel behind another drawer tab comes forward instead of closing', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    await act(async () => { (q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement).click(); });
    const id = useBrowserStore.getState().panels.find(p => p.contentType === 'cluster-detail')!.id;
    useDrawerTabsStore.setState({ hidden: { [id]: 0 }, active: { 0: 'other' } });
    await act(async () => { (q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement).click(); });
    expect(useBrowserStore.getState().panels.some(p => p.id === id)).toBe(true);
    expect(useDrawerTabsStore.getState().active[0]).toBe(id);
  });

  it('minimized dataset panels are not rail tiles (3.2): they are labels in the minimized-panels bar', async () => {
    useBrowserStore.setState({ panels: [datasetPanel('p1'), datasetPanel('p2', true)] } as never);
    await act(async () => { root.render(<SidebarIconStrip />); });
    expect(q('[data-testid="panel-rail-restore-p2"]')).toBeNull();
    expect(document.querySelector('[data-panel-restore-id]')).toBeNull();
  });

  it('keyboard focus shows the full name and description, tied to the tile', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const tile = q('[data-testid="panel-rail-footprint-analysis"]') as HTMLButtonElement;
    await act(async () => { tile.focus(); });
    const tip = document.querySelector('[data-testid="panel-rail-tooltip"]');
    expect(tip?.textContent).toContain('Footprints');
    expect(tip?.textContent).toContain('What is bound at a footprint');
    expect(tile.getAttribute('aria-describedby')).toBe('panel-rail-tooltip');
    await act(async () => { tile.blur(); });
    expect(document.querySelector('[data-testid="panel-rail-tooltip"]')).toBeNull();
  });

  it('Escape closes the tooltip and is consumed (it does not also clear the selection behind)', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const tile = q('[data-testid="panel-rail-footprint-analysis"]') as HTMLButtonElement;
    await act(async () => { tile.focus(); });
    expect(document.querySelector('[data-testid="panel-rail-tooltip"]')).not.toBeNull();
    const esc = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    await act(async () => { document.dispatchEvent(esc); });
    expect(esc.defaultPrevented).toBe(true);
    expect(document.querySelector('[data-testid="panel-rail-tooltip"]')).toBeNull();
  });

  it('a cancelled long press leaves no state behind: the next click opens the panel', async () => {
    useRailFoldStore.setState({ folds: { reads: false } });
    await act(async () => { root.render(<SidebarIconStrip />); });
    const a = q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement;
    const b = q('[data-testid="panel-rail-read-stats"]') as HTMLButtonElement;
    vi.useFakeTimers();
    try {
      const touch = (type: string, el: HTMLElement) => el.dispatchEvent(Object.assign(new MouseEvent(type, { bubbles: true }), { pointerType: 'touch' }));
      await act(async () => { touch('pointerdown', a); vi.advanceTimersByTime(600); });
      expect(document.querySelector('[data-testid="panel-rail-tooltip"]')?.textContent).toContain('Clusters');
      await act(async () => { touch('pointercancel', a); });
    } finally {
      vi.useRealTimers();
    }
    await act(async () => { b.click(); });
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'read-stats')).toBe(true);
  });

  it('a long press on a tile shows its name without opening it', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const a = q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement;
    vi.useFakeTimers();
    try {
      const touch = (type: string) => a.dispatchEvent(Object.assign(new MouseEvent(type, { bubbles: true }), { pointerType: 'touch' }));
      await act(async () => { touch('pointerdown'); vi.advanceTimersByTime(600); touch('pointerup'); a.click(); });
    } finally {
      vi.useRealTimers();
    }
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'cluster-detail')).toBe(false);
  });

  it('in the linked split view (no analysis panels drawn) the panel tiles wait', async () => {
    useBrowserStore.setState({ viewMode: 'linkedSplit' } as never);
    try {
      await act(async () => { root.render(<SidebarIconStrip />); });
      const tile = q('[data-testid="panel-rail-cluster-detail"]') as HTMLButtonElement;
      expect(tile.getAttribute('aria-disabled')).toBe('true');
      await act(async () => { tile.click(); });
      expect(useBrowserStore.getState().panels.some(p => p.contentType === 'cluster-detail')).toBe(false);
    } finally {
      useBrowserStore.setState({ viewMode: 'sideBySide' } as never);
    }
  });

  it('the Panels menu hides a launcher', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    await act(async () => { (q('[data-testid="panel-rail-configure"]') as HTMLButtonElement).click(); });
    const menu = document.querySelector('[data-testid="panel-rail-menu"]')!;
    expect(menu.textContent).toContain('Rail panels');
    const box = Array.from(menu.querySelectorAll('label')).find(l => l.textContent?.includes('Rules'))!.querySelector('input')!;
    await act(async () => { box.click(); });
    expect(useBrowserStore.getState().hiddenStripPanels.has('cluster-features')).toBe(true);
    expect(q('[data-testid="panel-rail-cluster-features"]')).toBeNull();
  });

  it('does not show the retired floating coach mark popup over the reads', async () => {
    usePanelLauncherStore.setState({ coachSeen: false });
    await act(async () => { root.render(<SidebarIconStrip />); });
    expect(document.querySelector('[data-testid="panel-rail-coach"]')).toBeNull();
  });

  it('the rail stays beside the open settings sidebar with section tabs inside the drawer', async () => {
    useBrowserStore.setState({ sidebarOpen: true, activeSection: 'view' } as never);
    const props = { onExport: () => {}, onCopyLink: () => {}, linkCopied: false, onAutozoom: () => {} };
    await act(async () => { root.render(<Sidebar {...props} />); });
    expect(q('[data-testid="settings-sidebar"]')).not.toBeNull();
    expect(q('[data-testid="panel-rail"]')).not.toBeNull();
    expect(q('[data-testid="settings-toggle"]')).toBeNull();
    expect(q('[data-testid="settings-rail-toggle"]')!.getAttribute('aria-pressed')).toBe('true');
    expect(q('[data-testid="settings-tab-view"]')!.getAttribute('aria-selected')).toBe('true');
    await act(async () => { usePanelLauncherStore.setState({ mode: 'strip' }); });
    expect(q('[data-testid="panel-rail"]')).toBeNull();
    expect(q('[data-testid="settings-rail-toggle"]')!.getAttribute('aria-pressed')).toBe('true');
  });
});

describe('the Analysis panels setting', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    localStorage.clear();
    usePanelLauncherStore.setState({ mode: 'strip' });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    usePanelLauncherStore.setState({ mode: 'strip' });
  });

  it('switches the mode and saves it for this viewer (not in the session)', async () => {
    await act(async () => { root.render(<PanelLauncherSettings />); });
    expect(container.querySelector('[data-setting-id="view.panel-launcher"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="panel-launcher-strip"]')!.getAttribute('aria-checked')).toBe('true');
    await act(async () => { (container.querySelector('[data-testid="panel-launcher-rail"]') as HTMLButtonElement).click(); });
    expect(usePanelLauncherStore.getState().mode).toBe('rail');
    expect(localStorage.getItem(PANEL_LAUNCHER_STORAGE_KEY)).toBe('rail');
    expect(container.querySelector('[data-testid="panel-launcher-rail"]')!.getAttribute('aria-checked')).toBe('true');
  });

  it('behaves as a radio group: one tab stop, arrows choose', async () => {
    await act(async () => { root.render(<PanelLauncherSettings />); });
    const strip = container.querySelector('[data-testid="panel-launcher-strip"]') as HTMLButtonElement;
    const rail = container.querySelector('[data-testid="panel-launcher-rail"]') as HTMLButtonElement;
    expect([strip.tabIndex, rail.tabIndex]).toEqual([0, -1]);
    await act(async () => { strip.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true })); });
    expect(usePanelLauncherStore.getState().mode).toBe('rail');
    expect(document.activeElement).toBe(rail);
    expect([strip.tabIndex, rail.tabIndex]).toEqual([-1, 0]);
  });

  it('is findable in the palette and the settings search, with an on/off toggle', () => {
    expect(allSettings()).toContain(PANEL_LAUNCHER_SETTINGS.mode);
    expect(PANEL_LAUNCHER_SETTINGS.mode.toggle!.get()).toBe(false);
    PANEL_LAUNCHER_SETTINGS.mode.toggle!.set(true);
    expect(usePanelLauncherStore.getState().mode).toBe('rail');
    expect(PANEL_LAUNCHER_SETTINGS.mode.toggle!.get()).toBe(true);
  });
});

describe('rail groups (layout A)', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    localStorage.clear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    useBrowserStore.setState({
      panels: [datasetPanel('p1')], datasets: [{ id: 'ds-p1', label: 'napa_ddda', color: '#2563eb' }],
      hiddenStripPanels: new Set(), sidebarOpen: false, publicMode: false,
    } as never);
    usePanelLauncherStore.setState({ mode: 'rail', coachSeen: true });
    useRailFoldStore.setState({ folds: {}, autoFold: true });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    usePanelLauncherStore.setState({ mode: 'strip' });
  });
  const q = (sel: string) => container.querySelector(sel) as HTMLElement | null;

  it('a header per group in rail order; folded groups show a colour strip of their tiles and no tiles', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    const headers = Array.from(container.querySelectorAll('[data-rail-group-header]')).map(el => el.getAttribute('data-rail-group-header'));
    expect(headers).toEqual(['find', 'reads', 'data', 'view', 'tools']);
    expect(q('[data-testid="panel-rail-group-find"]')!.getAttribute('aria-expanded')).toBe('true');
    expect(q('[data-testid="panel-rail-group-view"]')!.getAttribute('aria-expanded')).toBe('false');
    const strip = q('[data-testid="panel-rail-group-view-strip"]')!;
    expect(strip.getAttribute('data-rail-group-panels')).toBe('colormap cluster-features');
    expect(strip.querySelectorAll('.fb-rail-group-strip-bar > span')).toHaveLength(2);
    expect(q('[data-testid="panel-rail-colormap"]')).toBeNull();
    // Headers and strips are not tiles (arrow keys and tile order skip them).
    expect(strip.hasAttribute('data-rail-tile')).toBe(false);
    // The Library's colour is in the Data strip.
    expect(q('[data-testid="panel-rail-group-data-strip"]')!.getAttribute('data-rail-group-panels')).toBe('track-browser library circular-genome dataset-layout');
  });

  it('the strip unfolds its group (remembered in localStorage, not the session) and the tile opens its panel', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    await act(async () => { q('[data-testid="panel-rail-group-view-strip"]')!.click(); });
    expect(q('[data-testid="panel-rail-group-view-strip"]')).toBeNull();
    expect(JSON.parse(localStorage.getItem(RAIL_FOLDS_STORAGE_KEY)!).folds).toEqual({ view: false });
    await act(async () => { (q('[data-testid="panel-rail-colormap"]') as HTMLButtonElement).click(); });
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'colormap')).toBe(true);
    // The header folds it again.
    await act(async () => { useBrowserStore.getState().closeAnalysisPanel(useBrowserStore.getState().panels.find(p => p.contentType === 'colormap')!.id); });
    await act(async () => { q('[data-testid="panel-rail-group-view"]')!.click(); });
    expect(q('[data-testid="panel-rail-group-view-strip"]')).not.toBeNull();
    expect(JSON.parse(localStorage.getItem(RAIL_FOLDS_STORAGE_KEY)!).folds).toEqual({ view: true });
  });

  it('auto-fold: the open panel\'s group never folds (railAutoFold); off, the viewer\'s fold wins', async () => {
    await act(async () => { root.render(<SidebarIconStrip />); });
    await act(async () => { useBrowserStore.getState().openAnalysisPanel('primer-design' as never); });
    expect(q('[data-testid="panel-rail-group-tools-strip"]')).toBeNull();
    expect(q('[data-testid="panel-rail-primer-design"]')!.getAttribute('aria-pressed')).toBe('true');
    expect(q('[data-testid="panel-rail-group-tools"]')!.title).toContain('stays unfolded');
    await act(async () => { useRailFoldStore.getState().setAutoFold(false); });
    expect(q('[data-testid="panel-rail-group-tools-strip"]')).not.toBeNull();
    await act(async () => { useRailFoldStore.getState().setAutoFold(true); });
    // Minimized: its tile (with the dot) is the way back, so the group stays unfolded too.
    const id = useBrowserStore.getState().panels.find(p => p.contentType === 'primer-design')!.id;
    await act(async () => { useBrowserStore.getState().setPanelCollapsed(id, true); });
    expect(q('[data-testid="panel-rail-group-tools-strip"]')).toBeNull();
    expect(q('[data-testid="panel-rail-primer-design"] .fb-rail-tile-dot')).not.toBeNull();
  });

  it('expandRailGroupFor (tour) unfolds the group that holds a tile', async () => {
    const { expandRailGroupFor } = await import('../../utils/guidedTour');
    useRailFoldStore.setState({ folds: { view: true } });
    await act(async () => { root.render(<SidebarIconStrip />); });
    expect(q('[data-testid="panel-rail-cluster-features"]')).toBeNull();
    let unfolded = false;
    await act(async () => { unfolded = expandRailGroupFor('cluster-features'); });
    expect(unfolded).toBe(true);
    expect(q('[data-testid="panel-rail-cluster-features"]')).not.toBeNull();
    expect(expandRailGroupFor('cluster-features')).toBe(false);
  });

  it('railLaunchers puts a header before each group and a strip in place of a folded group\'s tiles', () => {
    const items = railLaunchers(getGroupedAnalysisPanels(), [], {
      library: true, libraryOpen: false, datasets: [], folded: (g, open) => g === 'reads' && !open,
    });
    const kinds = items.map(i => `${i.kind}:${i.key}`);
    expect(kinds.slice(0, 1)).toEqual(['header:group-find']);
    const at = kinds.indexOf('header:group-reads');
    expect(kinds[at + 1]).toBe('strip:group-reads-strip');
    expect(kinds).not.toContain('panel:read-stats');
  });
});

describe('rail tile colours', () => {
  it('give every panel colour 4.5:1 under the white icon and keep the light ones close to their hue', () => {
    for (const plugin of getAllAnalysisPanels()) {
      expect(whiteContrast(railTileColor(plugin.headerColor)), plugin.contentType).toBeGreaterThanOrEqual(4.5);
    }
    // Already dark enough: unchanged.
    expect(railTileColor('#2563eb')).toBe('#2563eb');
    // Footprints' emerald (2.5:1) is darkened, still green.
    const fp = railTileColor('#10b981');
    expect(fp).not.toBe('#10b981');
    const [r, g, b] = [1, 3, 5].map(i => parseInt(fp.slice(i, i + 2), 16));
    expect(g).toBeGreaterThan(r);
    expect(g).toBeGreaterThan(b);
  });

  it('give every panel shown on the rail its own colour', () => {
    const shown = getAllAnalysisPanels().filter(p => !HIDDEN_PANELS.has(p.contentType));
    const byColour = new Map<string, string[]>();
    for (const p of shown) {
      const c = railTileColor(p.headerColor).toLowerCase();
      byColour.set(c, [...(byColour.get(c) ?? []), p.contentType]);
    }
    expect([...byColour.values()].filter(types => types.length > 1)).toEqual([]);
  });
});
