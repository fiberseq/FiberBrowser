/**
 * The minimized-panels bar (3.2, DESIGN_POPOUT_CHECKPOINTS §2; owner: minimized panels "get lost under all the
 * analysis panels"). One thin bar of labels, directly below the dataset panels and above the analysis panels (or, by
 * the setting, between the main controls and the datasets), shown only while something is minimized.
 * - Each label: the dataset's colour and name (and "pop-out of <source>" for a pop-out).
 * - Click restores; right-click: Restore, Close, Restore all; drag a label onto the panels to restore it there
 *   (TrackContainer's panel drop zones do the placing).
 * - Minimizing: the panel shrinks into its label (~300 ms, minimizeMotion), the bar pulses once and a non-modal
 *   notice says "<name> minimized — Restore". Restoring plays the motion back. Reduced motion: no motion or pulse.
 */
import { useEffect, useLayoutEffect, useRef, useState, type DragEvent as ReactDragEvent } from 'react';
import { createPortal } from 'react-dom';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { onPanelCollapse, useMinimizedBarStore, type MinimizedBarPosition } from '../../stores/minimizedBarStore';
import { useDatasetActions } from '../../hooks/useDatasetActions';
import { closeSplitPanels } from '../../utils/splitPanels';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import type { PanelConfig } from '../../types';
import { ChevronDown, X } from '../ui/Icons';
import { foldIn, isHost } from '../../features/graphPanel/hostMode';
import { railTileColor } from '../../utils/railTileColor';
import { clampMenuPosition } from './read-track/readMenuModel';
import { minimizedLabels, minimizedPanels } from './minimizedTray';
import { afterPaint, flyGhost, labelElement, labelRect, motionAllowed, panelRect } from './minimizeMotion';
import { openPopoutTreeSidebar } from '../../features/popoutTree/popoutTreeActions';
import { usePopoutTreeStore } from '../../features/popoutTree/popoutTreeStore';

export const MINIMIZED_BAR_HEIGHT = 34;

/** Restore every minimized dataset panel (one undo step). */
export function restoreAllMinimized(): void {
  const s = useBrowserStore.getState();
  const ids = minimizedPanels(s.panels).map(p => p.id);
  if (!ids.length) return;
  for (const id of ids) useBrowserStore.getState().setPanelCollapsed(id, false, { history: ids.length > 1 ? false : undefined });
  if (ids.length > 1) useBrowserStore.getState().pushSnapshot?.('Restore all panels', { kind: 'layout' });
}

/** Close a minimized panel as its header's × does: the last panel of a split closes the split; a dataset's only panel
 *  closes the dataset (Undo brings it back); otherwise only the panel. */
export function closeMinimizedPanel(panelId: string, removeDataset: (datasetId: string) => void): void {
  const s = useBrowserStore.getState();
  const panel = s.panels.find(p => p.id === panelId);
  if (!panel) return;
  // A graph pop-out folds back into its graph (its reads and state stay in the host), as its header's × does.
  const graphHost = s.panels.find(p => p.id === panel.graphMemberOf);
  if (isHost(graphHost) && graphHost.graphView?.handoff?.shown !== 'linear') { foldIn(graphHost.id, [panel.id]); return; }
  const groupId = panel.readSubset?.groupId;
  if (groupId && !s.panels.some(p => p.id !== panel.id && p.readSubset?.groupId === groupId)) { void closeSplitPanels(groupId); return; }
  const sibling = Boolean(panel.datasetId) && s.panels.some(p => p.id !== panel.id && p.contentType === 'dataset' && p.datasetId === panel.datasetId);
  if (panel.datasetId && !sibling) removeDataset(panel.datasetId); else s.removePanel(panel.id);
}

function panelName(panel: PanelConfig | undefined): string {
  if (!panel) return 'Panel';
  const ds = useBrowserStore.getState().datasets.find(d => d.id === panel.datasetId);
  return ds ? getDatasetDisplayLabel(ds, 32) : (panel.datasetId ?? 'Panel');
}

function panelColor(panel: PanelConfig | undefined): string {
  if (!panel) return '#666666';
  const ds = useBrowserStore.getState().datasets.find(d => d.id === panel.datasetId);
  return panel.readSubset?.colour || ds?.color || '#666666';
}

/**
 * The motion, pulse and notice for every minimize / restore that goes through setPanelCollapsed (the header, the
 * Layout panel, the bar, a notebook). Mounted once by TrackContainer, whether or not the bar shows.
 */
export function useMinimizeAnnouncer(enabled: boolean): void {
  useEffect(() => {
    if (!enabled) return undefined;
    return onPanelCollapse(({ panelId, collapsed }) => {
      const s = useBrowserStore.getState();
      const panel = s.panels.find(p => p.id === panelId);
      if (!panel || panel.contentType !== 'dataset') return;
      const motion = motionAllowed(s.exportInProgress);
      const bar = useMinimizedBarStore.getState();
      const color = panelColor(panel);
      if (collapsed) {
        const from = motion ? panelRect(panelId) : null;
        if (motion) bar.startPulse();
        bar.showNotice([panelId]);
        if (from) afterPaint(() => { const to = labelRect(panelId); if (to) flyGhost(from, to, color); });
      } else {
        const notice = bar.notice;
        if (notice?.panelIds.includes(panelId)) {
          const rest = notice.panelIds.filter(id => id !== panelId);
          if (rest.length) useMinimizedBarStore.setState({ notice: { ...notice, panelIds: rest } });
          else bar.dismissNotice(notice.id);
        }
        const from = motion ? labelRect(panelId) : null;
        if (from) afterPaint(() => { const to = panelRect(panelId); if (to) flyGhost(from, to, color); });
      }
    });
  }, [enabled]);
}

interface MenuState { panelId: string; x: number; y: number }

export function MinimizedBar({ position, onLabelDragStart, onLabelDragEnd }: {
  position: MinimizedBarPosition;
  /** Start a panel drag from a label (TrackContainer's drop zones place it, then it is restored). */
  onLabelDragStart?: (e: ReactDragEvent, panelId: string) => void;
  onLabelDragEnd?: () => void;
}) {
  const { panels, datasets } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets })));
  const popoutNodeCount = usePopoutTreeStore(s => s.nodeOrder.filter(id => s.nodes[id]?.kind === 'popout').length);
  const pulse = useMinimizedBarStore(s => s.pulse);
  const { handleRemove } = useDatasetActions();
  const [menu, setMenu] = useState<MenuState | null>(null);
  const barRef = useRef<HTMLDivElement>(null);
  // The pulse restarts its animation in place (no remount: focus and the bar's scroll stay).
  useEffect(() => {
    const el = barRef.current;
    if (!el || pulse <= 0) return;
    el.classList.remove('fb-minbar-pulse');
    void el.offsetWidth;
    el.classList.add('fb-minbar-pulse');
  }, [pulse]);
  const labels = minimizedLabels(panels, datasets);
  if (labels.length === 0) return null;
  const restore = (id: string) => useBrowserStore.getState().setPanelCollapsed(id, false);
  return (
    <div
      data-testid="minimized-bar"
      data-position={position}
      data-pulse={pulse > 0 ? 'true' : 'false'}
      role="toolbar"
      aria-label="Minimized panels"
      ref={barRef}
      className="flex flex-shrink-0 items-center gap-1.5 overflow-x-auto overflow-y-hidden whitespace-nowrap border-y border-gray-200 bg-gray-50 px-2 dark:border-gray-700 dark:bg-gray-800/50"
      style={{ height: MINIMIZED_BAR_HEIGHT }}
    >
      <span className="mr-0.5 flex-shrink-0 text-[11px] text-gray-500 dark:text-gray-400" title="Minimized panels: click one to restore it, drag it onto the panels to restore it there, right-click for more">
        Minimized
      </span>
      {labels.map(label => (
        <button
          key={label.panelId}
          type="button"
          data-minimized-label=""
          data-testid={`minimized-label-${label.panelId}`}
          data-panel-restore-id={label.panelId}
          data-tour="panel-expand"
          draggable={Boolean(onLabelDragStart)}
          onDragStart={onLabelDragStart ? e => onLabelDragStart(e, label.panelId) : undefined}
          onDragEnd={onLabelDragEnd}
          onClick={() => restore(label.panelId)}
          onContextMenu={e => { e.preventDefault(); setMenu({ panelId: label.panelId, x: e.clientX, y: e.clientY }); }}
          className="flex flex-shrink-0 items-center gap-1.5 rounded-md px-2.5 py-[3px] text-[12px] text-white shadow-sm transition-[filter] hover:brightness-110 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-brand-500"
          // The dataset's colour, darkened only as far as white text needs (4.5:1), as the rail's tiles are.
          style={{ backgroundColor: railTileColor(label.color) }}
          title={`${label.hover}\n\nClick to restore; drag onto the panels to restore it there; right-click for more`}
        >
          <ChevronDown size={11} className="rotate-180 opacity-80" aria-hidden="true" />
          <span className="max-w-[16rem] truncate font-medium">{label.name}</span>
          {label.popOutOf && <span className="text-[11px] opacity-85" data-testid={`minimized-popout-${label.panelId}`}>pop-out of {label.popOutOf}</span>}
        </button>
      ))}
      <button
        type="button"
        onClick={openPopoutTreeSidebar}
        data-testid="minimized-bar-tree-button"
        className="ml-auto flex flex-shrink-0 items-center gap-1 rounded-md border border-gray-300 bg-white px-2 py-[2px] text-[11.5px] font-medium text-gray-700 shadow-sm hover:bg-gray-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-brand-500 dark:border-white/15 dark:bg-white/10 dark:text-gray-100 dark:hover:bg-white/15"
        title="Open Pop-out tree in the Data sidebar"
      >
        <span>Tree</span>
        {popoutNodeCount > 0 && (
          <span className="rounded bg-brand-600/15 px-1 text-[10px] font-semibold tabular-nums text-brand-700 dark:bg-brand-400/20 dark:text-brand-200">
            {popoutNodeCount}
          </span>
        )}
      </button>
      {menu && (
        <MinimizedMenu
          menu={menu}
          count={labels.length}
          onClose={() => setMenu(null)}
          onRestore={() => restore(menu.panelId)}
          onClosePanel={() => closeMinimizedPanel(menu.panelId, handleRemove)}
          onRestoreAll={restoreAllMinimized}
        />
      )}
    </div>
  );
}

function MinimizedMenu({ menu, count, onClose, onRestore, onClosePanel, onRestoreAll }: {
  menu: MenuState; count: number; onClose: () => void; onRestore: () => void; onClosePanel: () => void; onRestoreAll: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [place, setPlace] = useState<{ left: number; top: number }>({ left: menu.x, top: menu.y });
  useLayoutEffect(() => {
    // Inside the window (the bar can sit near its bottom: the menu opens above the pointer then).
    const el = ref.current;
    if (!el || typeof window === 'undefined') return;
    setPlace(clampMenuPosition(menu.x, menu.y, { width: el.offsetWidth || 170, height: el.offsetHeight || 110 },
      { width: window.innerWidth, height: window.innerHeight }));
  }, [menu.x, menu.y]);
  useEffect(() => {
    const label = () => labelElement(menu.panelId);
    const close = (refocus: boolean) => { onClose(); if (refocus) label()?.focus(); };
    const away = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) close(false); };
    // The menu's keys stay in the menu (the arrows never zoom or pan the genome behind it).
    const key = (e: KeyboardEvent) => {
      if (!ref.current) return;
      const items = [...ref.current.querySelectorAll<HTMLElement>('[role="menuitem"]')];
      const at = items.indexOf(document.activeElement as HTMLElement);
      let next: number | null = null;
      if (e.key === 'Escape' || e.key === 'Tab') { e.preventDefault(); e.stopPropagation(); close(true); return; }
      if (e.key === 'ArrowDown') next = (at + 1) % items.length;
      else if (e.key === 'ArrowUp') next = (at - 1 + items.length) % items.length;
      else if (e.key === 'Home') next = 0;
      else if (e.key === 'End') next = items.length - 1;
      else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') next = Math.max(0, at);
      if (next == null) return;
      e.preventDefault();
      e.stopPropagation();
      items[next]?.focus();
    };
    document.addEventListener('mousedown', away, true);
    window.addEventListener('keydown', key, true);
    ref.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    return () => { document.removeEventListener('mousedown', away, true); window.removeEventListener('keydown', key, true); };
  }, [onClose, menu.panelId]);
  const item = (testId: string, text: string, run: () => void, danger = false) => (
    <button type="button" role="menuitem" data-testid={testId}
      onClick={() => { onClose(); run(); }}
      className={`block w-full px-3 py-1.5 text-left text-[12px] hover:bg-gray-100 focus:bg-gray-100 focus:outline-none dark:hover:bg-white/10 dark:focus:bg-white/10 ${danger ? 'text-red-600 dark:text-red-400' : 'text-gray-800 dark:text-gray-100'}`}>
      {text}
    </button>
  );
  return createPortal(
    <div ref={ref} role="menu" data-testid="minimized-menu" aria-label="Minimized panel"
      className="fixed z-[1000] min-w-[150px] rounded-md border border-gray-200 bg-white py-1 shadow-lg dark:border-white/10 dark:bg-dark-surface"
      style={{ left: place.left, top: place.top }}>
      {item('minimized-menu-restore', 'Restore', onRestore)}
      {item('minimized-menu-close', 'Close', onClosePanel, true)}
      {item('minimized-menu-restore-all', count > 1 ? `Restore all (${count})` : 'Restore all', onRestoreAll)}
    </div>,
    document.body,
  );
}

/** "<name> minimized — Restore": non-modal (role=status), waits while hovered or focused, gone after a few seconds. */
export function MinimizedNotice() {
  const notice = useMinimizedBarStore(s => s.notice);
  const panels = useBrowserStore(s => s.panels);
  const still = notice ? notice.panelIds.filter(id => panels.some(p => p.id === id && p.collapsed)) : [];
  // Its panels came back another way (undo, a session, the Layout panel): the notice ends, so a redo or a session
  // that minimizes them again never brings it back.
  const stale = Boolean(notice) && still.length === 0;
  useEffect(() => { if (stale && notice) useMinimizedBarStore.getState().dismissNotice(notice.id); }, [stale, notice]);
  if (!notice || !still.length) return null;
  const { dismissNotice, pauseNotice, resumeNotice } = useMinimizedBarStore.getState();
  const text = still.length === 1 ? `${panelName(panels.find(p => p.id === still[0]))} minimized` : `${still.length} panels minimized`;
  return (
    <div role="status" aria-live="polite" className="pointer-events-none absolute bottom-3 left-1/2 z-[46] -translate-x-1/2">
      <div data-testid="minimized-notice"
        className="pointer-events-auto flex items-center gap-2 rounded-fb border border-gray-300 bg-gray-900 px-2.5 py-1.5 text-[12px] text-white shadow-lg dark:border-white/15 dark:bg-gray-100 dark:text-gray-900"
        onMouseEnter={pauseNotice}
        onMouseLeave={e => { if (!e.currentTarget.contains(document.activeElement)) resumeNotice(); }}
        onFocus={pauseNotice}
        onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null) && !e.currentTarget.matches(':hover')) resumeNotice(); }}>
        <span className="min-w-0 max-w-[24rem] truncate">{text}</span>
        <span aria-hidden="true" className="opacity-60">—</span>
        <button type="button" data-testid="minimized-notice-restore"
          onClick={() => { for (const id of still) useBrowserStore.getState().setPanelCollapsed(id, false); dismissNotice(notice.id); }}
          className="rounded px-1.5 py-0.5 font-semibold text-sky-300 hover:bg-white/10 dark:text-sky-700 dark:hover:bg-black/5">Restore</button>
        <button type="button" aria-label="Dismiss" onClick={() => dismissNotice(notice.id)} className="rounded px-1 opacity-70 hover:opacity-100">
          <X size={12} />
        </button>
      </div>
    </div>
  );
}
