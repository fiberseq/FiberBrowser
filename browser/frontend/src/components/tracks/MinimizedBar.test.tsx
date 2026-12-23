import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../api/sharedFetch')>()),
  fetchJson: vi.fn(),
}));
import { useBrowserStore } from '../../stores/browserStore';
import {
  MINIMIZED_BAR_STORAGE_KEY, initialMinimizedBarPosition, onPanelCollapse, useMinimizedBarStore,
} from '../../stores/minimizedBarStore';
import type { PanelConfig } from '../../types';
import { MinimizedBar, MinimizedNotice, restoreAllMinimized, useMinimizeAnnouncer } from './MinimizedBar';
import { minimizedBarPlacement, minimizedBarShown, minimizedBarSlot, minimizedLabels } from './minimizedTray';
import { flyGhost, motionAllowed, MINIMIZE_MOTION_MS } from './minimizeMotion';
import { applyParitySettings, paritySnapshot } from '../../hooks/jupyterParityBridge';
import { applyImportedState, collectFrontendState } from '../../api/session';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const panel = (id: string, datasetId: string, extra: Partial<PanelConfig> = {}): PanelConfig => ({
  id, contentType: 'dataset', datasetId, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0, ...extra,
} as PanelConfig);
const analysis = (id: string, row: number): PanelConfig => ({
  id, contentType: 'history', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: row,
} as PanelConfig);
const DATASETS = [
  { id: 'a', label: 'Sample A', color: '#2563eb', path: '/x/a.bam' },
  { id: 'b', label: 'Sample B', color: '#dc2626', path: '/x/b.bam' },
  { id: 'c', label: 'Sample C', color: '#16a34a', path: '/x/c.bam' },
];

/** prefers-reduced-motion as the test says, and the Web Animations API (jsdom has none). */
function motion(reduce: boolean) {
  window.matchMedia = ((q: string) => ({
    matches: reduce && q.includes('reduce'), media: q, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
  (HTMLElement.prototype as unknown as { animate: unknown }).animate = function animate() {
    const anim = { onfinish: null as null | (() => void), oncancel: null as null | (() => void) };
    setTimeout(() => anim.onfinish?.(), MINIMIZE_MOTION_MS);
    return anim;
  };
}

function Host() {
  useMinimizeAnnouncer(true);
  return (
    <div>
      <div data-panel-id="pa" />
      <MinimizedBar position={useMinimizedBarStore(s => s.position)} />
      <MinimizedNotice />
    </div>
  );
}

let container: HTMLDivElement;
let root: Root;
const q = (sel: string) => container.querySelector(sel) as HTMLElement | null;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'requestAnimationFrame'] });
  localStorage.clear();
  motion(false);
  useMinimizedBarStore.setState({ position: 'below-datasets', notice: null, pulse: 0 });
  useBrowserStore.setState({
    datasets: DATASETS as never,
    panels: [panel('pa', 'a'), panel('pb', 'b'), panel('pc', 'c'), analysis('h', 1)],
    fullViewPanelId: null, exportInProgress: false,
  } as never);
  // Labels and panels have a size on the page (jsdom lays nothing out).
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({ left: 10, top: 20, width: 100, height: 50, right: 110, bottom: 70, x: 10, y: 20, toJSON() {} } as DOMRect);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.querySelectorAll('[data-minimize-ghost]').forEach(g => g.remove());
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('where the bar goes and what it lists', () => {
  it('below the last row with a dataset panel; above every row by the setting, or when no dataset panel shows', () => {
    const rows = [{ panels: [panel('pa', 'a')] }, { panels: [panel('pb', 'b'), analysis('x', 1)] }, { panels: [analysis('h', 2)] }];
    expect(minimizedBarSlot(rows, 'below-datasets')).toBe(1);
    expect(minimizedBarSlot(rows, 'above-datasets')).toBe(-1);
    expect(minimizedBarSlot([{ panels: [analysis('h', 0)] }], 'below-datasets')).toBe(-1);
    expect(minimizedBarSlot([], 'below-datasets')).toBe(-1);
  });

  it('only while a dataset panel is minimized; labels in the panels\' order with colour, name and pop-out source', () => {
    expect(minimizedBarShown(useBrowserStore.getState().panels)).toBe(false);
    const panels = [panel('pc', 'c', { collapsed: true }), panel('pa', 'a'), panel('pb', 'b', { collapsed: true, popOutOf: 'a' }),
      { ...analysis('h', 1), collapsed: true }];
    expect(minimizedBarShown(panels)).toBe(true);
    const labels = minimizedLabels(panels, DATASETS as never);
    expect(labels.map(l => l.panelId)).toEqual(['pc', 'pb']);
    expect(labels[0]).toMatchObject({ name: 'Sample C', color: '#16a34a', popOutOf: null });
    expect(labels[1]).toMatchObject({ name: 'Sample B', color: '#dc2626', popOutOf: 'Sample A' });
  });
});

describe('the position setting', () => {
  it('defaults to below the datasets, is remembered on this computer and ignores unknown values', () => {
    expect(initialMinimizedBarPosition()).toBe('below-datasets');
    useMinimizedBarStore.getState().setPosition('above-datasets');
    expect(localStorage.getItem(MINIMIZED_BAR_STORAGE_KEY)).toBe('above-datasets');
    expect(initialMinimizedBarPosition()).toBe('above-datasets');
    useMinimizedBarStore.getState().setPosition('sideways' as never);
    expect(useMinimizedBarStore.getState().position).toBe('above-datasets');
    localStorage.setItem(MINIMIZED_BAR_STORAGE_KEY, 'junk');
    expect(initialMinimizedBarPosition()).toBe('below-datasets');
  });

  it('a notebook sets it and reads it back (BrowserClient.set_minimized_bar_position)', () => {
    applyParitySettings({ minimized_bar_position: 'above-datasets' } as never);
    expect(useMinimizedBarStore.getState().position).toBe('above-datasets');
    expect(paritySnapshot().minimized_bar_position).toBe('above-datasets');
    applyParitySettings({ minimized_bar_position: 'nowhere' } as never);
    expect(useMinimizedBarStore.getState().position).toBe('above-datasets');
  });
});

describe('the bar', () => {
  it('is absent with nothing minimized; a click restores (state kept, at once)', async () => {
    await act(async () => { root.render(<Host />); });
    expect(q('[data-testid="minimized-bar"]')).toBeNull();
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); useBrowserStore.getState().setPanelCollapsed('pb', true); });
    const bar = q('[data-testid="minimized-bar"]')!;
    expect(bar.getAttribute('data-position')).toBe('below-datasets');
    const labels = [...bar.querySelectorAll('[data-minimized-label]')];
    expect(labels.map(l => l.getAttribute('data-panel-restore-id'))).toEqual(['pa', 'pb']);
    expect((labels[0] as HTMLElement).style.backgroundColor).toBe('rgb(37, 99, 235)');
    expect(labels[0].getAttribute('data-tour')).toBe('panel-expand');
    const before = useBrowserStore.getState().panels.find(p => p.id === 'pb')!;
    await act(async () => { (labels[1] as HTMLElement).click(); });
    const after = useBrowserStore.getState().panels.find(p => p.id === 'pb')!;
    expect(after.collapsed).toBe(false);
    expect({ ...after, collapsed: true }).toEqual(before);
  });

  it('right-click: Restore, Close (as the header\'s ×) and Restore all', async () => {
    useBrowserStore.setState({ panels: [panel('pa', 'a', { collapsed: true }), panel('pa2', 'a', { collapsed: true }), panel('pb', 'b', { collapsed: true }), panel('pc', 'c')] } as never);
    await act(async () => { root.render(<Host />); });
    const open = async (id: string) => {
      await act(async () => {
        q(`[data-testid="minimized-label-${id}"]`)!.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, clientX: 5, clientY: 5 }));
      });
      return document.querySelector('[data-testid="minimized-menu"]') as HTMLElement;
    };
    let menu = await open('pa');
    expect([...menu.querySelectorAll('[role="menuitem"]')].map(b => b.textContent)).toEqual(['Restore', 'Close', 'Restore all (3)']);
    await act(async () => { (menu.querySelector('[data-testid="minimized-menu-restore"]') as HTMLElement).click(); });
    expect(useBrowserStore.getState().panels.find(p => p.id === 'pa')!.collapsed).toBe(false);
    // Close a panel whose dataset has another panel: only the panel goes.
    menu = await open('pa2');
    await act(async () => { (menu.querySelector('[data-testid="minimized-menu-close"]') as HTMLElement).click(); });
    expect(useBrowserStore.getState().panels.some(p => p.id === 'pa2')).toBe(false);
    expect(useBrowserStore.getState().datasets.some(d => d.id === 'a')).toBe(true);
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pc', true, { quiet: true }); });
    menu = await open('pb');
    await act(async () => { (menu.querySelector('[data-testid="minimized-menu-restore-all"]') as HTMLElement).click(); });
    expect(useBrowserStore.getState().panels.filter(p => p.collapsed)).toEqual([]);
    expect(document.querySelector('[data-testid="minimized-menu"]')).toBeNull();
  });

  it('restoreAllMinimized brings back every minimized dataset panel', () => {
    useBrowserStore.setState({ panels: [panel('pa', 'a', { collapsed: true }), panel('pb', 'b', { collapsed: true })] } as never);
    restoreAllMinimized();
    expect(useBrowserStore.getState().panels.every(p => !p.collapsed)).toBe(true);
  });
});

describe('minimize: motion, pulse and notice', () => {
  it('setPanelCollapsed announces before it changes the store; quiet and no-op calls do not', () => {
    const seen: Array<[string, boolean, boolean]> = [];
    const off = onPanelCollapse(e => seen.push([e.panelId, e.collapsed, Boolean(useBrowserStore.getState().panels.find(p => p.id === e.panelId)?.collapsed)]));
    useBrowserStore.getState().setPanelCollapsed('pa', true);
    useBrowserStore.getState().setPanelCollapsed('pa', true);            // no change
    useBrowserStore.getState().setPanelCollapsed('pb', true, { quiet: true });
    useBrowserStore.getState().setPanelCollapsed('pa', false);
    off();
    // Each seen while the panel was still in its old state.
    expect(seen).toEqual([['pa', true, false], ['pa', false, true]]);
  });

  it('a ghost flies from the panel to its label in ~300 ms, the bar pulses and the notice offers Restore', async () => {
    await act(async () => { root.render(<Host />); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); });
    expect(useBrowserStore.getState().panels.find(p => p.id === 'pa')!.collapsed).toBe(true);  // at once
    expect(q('[data-testid="minimized-bar"]')!.getAttribute('data-pulse')).toBe('true');
    expect(q('[data-testid="minimized-notice"]')!.textContent).toContain('Sample A minimized');
    await act(async () => { vi.advanceTimersByTime(40); });               // after the paint
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(1);
    await act(async () => { vi.advanceTimersByTime(MINIMIZE_MOTION_MS + 20); });
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(0);
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(q('[data-testid="minimized-bar"]')!.getAttribute('data-pulse')).toBe('false');
    await act(async () => { (q('[data-testid="minimized-notice-restore"]') as HTMLElement).click(); });
    expect(useBrowserStore.getState().panels.find(p => p.id === 'pa')!.collapsed).toBe(false);
    expect(q('[data-testid="minimized-notice"]')).toBeNull();
  });

  it('restoring plays the motion back (label to panel) and takes the panel off the notice', async () => {
    await act(async () => { root.render(<Host />); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); });
    await act(async () => { vi.advanceTimersByTime(2000); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', false); });
    expect(useMinimizedBarStore.getState().notice).toBeNull();
    await act(async () => { vi.advanceTimersByTime(40); });
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(1);
  });

  it('reduced motion: nothing moves or pulses; the notice still says what happened', async () => {
    motion(true);
    expect(motionAllowed()).toBe(false);
    await act(async () => { root.render(<Host />); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); });
    await act(async () => { vi.advanceTimersByTime(40); });
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(0);
    expect(q('[data-testid="minimized-bar"]')!.getAttribute('data-pulse')).toBe('false');
    expect(q('[data-testid="minimized-notice"]')).not.toBeNull();
  });

  it('no motion in exports or figure renders', () => {
    expect(motionAllowed(true)).toBe(false);
    (window as unknown as { __FIBERBROWSER_RENDER_MODE?: boolean }).__FIBERBROWSER_RENDER_MODE = true;
    try { expect(motionAllowed()).toBe(false); } finally { delete (window as unknown as { __FIBERBROWSER_RENDER_MODE?: boolean }).__FIBERBROWSER_RENDER_MODE; }
    expect(motionAllowed()).toBe(true);
  });

  it('a ghost is never left behind', () => {
    (HTMLElement.prototype as unknown as { animate: unknown }).animate = () => ({ onfinish: null, oncancel: null });
    flyGhost({ left: 0, top: 0, width: 10, height: 10 }, { left: 5, top: 5, width: 2, height: 2 }, '#000');
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(1);
    vi.advanceTimersByTime(MINIMIZE_MOTION_MS + 1001);
    expect(document.querySelectorAll('[data-minimize-ghost]')).toHaveLength(0);
  });
});

describe('sessions', () => {
  it('keep which panels are minimized, their order and a pop-out\'s source; restoring announces nothing', () => {
    useBrowserStore.setState({ panels: [panel('pb', 'b', { collapsed: true, popOutOf: 'a' }), panel('pa', 'a', { collapsed: true }), panel('pc', 'c')] } as never);
    const frontend = JSON.parse(JSON.stringify(collectFrontendState()));
    useBrowserStore.setState({ panels: [panel('pa', 'a'), panel('pb', 'b'), panel('pc', 'c')] } as never);
    const seen: string[] = [];
    const off = onPanelCollapse(e => seen.push(e.panelId));
    applyImportedState({ datasets: DATASETS, overlays: [], has_fasta: false, frontend, viewport: { chrom: 'chr1', start: 1, end: 2 } });
    off();
    const ps = useBrowserStore.getState().panels;
    expect(minimizedLabels(ps, DATASETS as never).map(l => [l.panelId, l.popOutOf])).toEqual([['pb', 'Sample A'], ['pa', null]]);
    expect(seen).toEqual([]);
  });
});

describe('Codex round 1 fixes', () => {
  it('the bar moves above the datasets in full view, or when below them it would be clipped', () => {
    const rows = [{ folded: false, hasDataset: true }, { folded: false, hasDataset: true }, { folded: false, hasDataset: false }];
    const base = { rows, top: 0, rowHeight: 200, rowHeaderHeight: 20, barHeight: 34, fullView: false };
    expect(minimizedBarPlacement('below-datasets', { ...base, containerHeight: 900 })).toBe('below-datasets');
    expect(minimizedBarPlacement('below-datasets', { ...base, containerHeight: 460 })).toBe('above-datasets');
    expect(minimizedBarPlacement('below-datasets', { ...base, containerHeight: 900, fullView: true })).toBe('above-datasets');
    expect(minimizedBarPlacement('above-datasets', { ...base, containerHeight: 900 })).toBe('above-datasets');
    // A folded row takes only its header.
    expect(minimizedBarPlacement('below-datasets', { ...base, rows: [{ folded: true, hasDataset: true }, rows[1]], containerHeight: 280 })).toBe('below-datasets');
  });

  it('a restore ends another panel\'s full view and unfolds the panel\'s row; each is one undo step', () => {
    const push = vi.fn();
    useBrowserStore.setState({
      panels: [panel('pa', 'a'), panel('pb', 'b', { collapsed: true, layoutRow: 1 }), panel('pc', 'c', { collapsed: true })],
      fullViewPanelId: 'pa', collapsedRows: new Set([1]), pushSnapshot: push, _historyStack: [{}],
    } as never);
    useBrowserStore.getState().setPanelCollapsed('pb', false);
    const s = useBrowserStore.getState();
    expect(s.fullViewPanelId).toBeNull();
    expect(s.collapsedRows.has(1)).toBe(false);
    expect(push).toHaveBeenCalledTimes(1);
    expect(push.mock.calls[0][0]).toBe('Restore panel');
    // Quiet (the tour): no undo step.
    useBrowserStore.getState().setPanelCollapsed('pa', true, { quiet: true });
    expect(push).toHaveBeenCalledTimes(1);
    // Restore all: one step for all of them.
    push.mockClear();
    restoreAllMinimized();
    expect(push.mock.calls.map(c => c[0])).toEqual(['Restore all panels']);
  });

  it('a notice whose panels came back another way ends (undo, a session), so a redo cannot bring it back', async () => {
    await act(async () => { root.render(<Host />); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); });
    expect(useMinimizedBarStore.getState().notice).not.toBeNull();
    // As an undo restores it: the store, not setPanelCollapsed.
    await act(async () => { useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.id === 'pa' ? { ...p, collapsed: false } : p)) })); });
    expect(useMinimizedBarStore.getState().notice).toBeNull();
    await act(async () => { useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.id === 'pa' ? { ...p, collapsed: true } : p)) })); });
    expect(q('[data-testid="minimized-notice"]')).toBeNull();
  });

  it('the menu keeps its keys (no genome shortcut behind it) and Escape returns to the label', async () => {
    useBrowserStore.setState({ panels: [panel('pa', 'a', { collapsed: true }), panel('pb', 'b', { collapsed: true })] } as never);
    await act(async () => { root.render(<Host />); });
    const outside = vi.fn();
    window.addEventListener('keydown', outside);
    try {
      await act(async () => {
        q('[data-testid="minimized-label-pa"]')!.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, clientX: 5, clientY: 5 }));
      });
      const menu = document.querySelector('[data-testid="minimized-menu"]') as HTMLElement;
      expect(document.activeElement?.textContent).toBe('Restore');
      await act(async () => { document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true })); });
      expect(document.activeElement?.textContent).toBe('Close');
      expect(outside).not.toHaveBeenCalled();
      await act(async () => { document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
      expect(document.querySelector('[data-testid="minimized-menu"]')).toBeNull();
      expect(document.activeElement).toBe(q('[data-testid="minimized-label-pa"]'));
      expect(menu.isConnected).toBe(false);
    } finally {
      window.removeEventListener('keydown', outside);
    }
  });

  it('pulsing keeps the bar mounted (focus stays on a label)', async () => {
    await act(async () => { root.render(<Host />); });
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pa', true); });
    const label = q('[data-testid="minimized-label-pa"]')!;
    label.focus();
    await act(async () => { useBrowserStore.getState().setPanelCollapsed('pb', true); });
    await act(async () => { vi.advanceTimersByTime(2000); });
    expect(q('[data-testid="minimized-label-pa"]')).toBe(label);
    expect(document.activeElement).toBe(label);
  });
});
