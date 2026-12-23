/**
 * The analysis panel launchers in the sidebar rail, the default place for them
 * (Settings › Reads & Display › Analysis panels: Sidebar rail; Strip (classic)
 * puts them back above the reads). The rail keeps its width: one tile per
 * panel, the size of the settings icons above but filled with the panel's
 * colour (its landmark) and a white panel icon, so the two groups read apart.
 * An open panel's tile is ringed. Hover, keyboard focus or a long press shows
 * the panel's full name and what it is for; the panel opens with its full name
 * in its header (or drawer tab).
 *
 * Clicking a tile does what the strip's chip does: opens the panel beside the
 * reads, or in the side drawer right next to the rail when the reads are too
 * narrow for both (it slides in from this edge); a panel behind another drawer
 * tab comes forward; an open panel closes.
 *
 * Rail layout A (3.2): the tiles sit in groups (Find, Reads, Variants, Compare,
 * Data, View, Tools, and Other for plugins with no group), each under a small
 * header that folds it to a strip of its tiles' colours (plugins/railGroups).
 * Folds are this viewer's preference (localStorage), with defaults by window
 * height; the group of an open panel stays unfolded (railAutoFold). Clicking a
 * folded group's strip unfolds it.
 *
 * Minimized dataset panels are not tiles here (3.2): at the bottom of the launchers they got lost under the
 * analysis panels, so they are labels in the minimized-panels bar under the datasets (components/tracks/MinimizedBar).
 */
import { useRetiredFindTiles } from '../../features/hub/findParams';
import { META_HIDDEN_PANELS, isMetaChrom } from '../../features/metaLocus/metaChrom';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useDafcStore } from '../../stores/dafcStore';
import { showDrawerPanel } from '../../stores/drawerTabsStore';
import { usePanelLauncherStore } from '../../stores/panelLauncherStore';
import { PreviewBadge } from '../ui/PreviewBadge';
import { PreviewRailHint } from './PreviewRailHint';
import { usePreviewsEnabled } from '../../utils/previewFeatures';
import { useWorkspaceStore } from '../../features/plots/workspace';
import { findOpenAnalysisPanel, getAnalysisPanelLabel, getGroupedAnalysisPanels } from '../../plugins/registry';
import { DEFAULT_RAIL_FOLD_PARAMS, RAIL_GROUP_LABELS, RAIL_GROUP_SHORT, isRailGroupFolded, type RailGroup } from '../../plugins/railGroups';
import { useRailFoldStore } from '../../stores/railFoldStore';
import type { GroupedPlugins } from '../../plugins/registry';
import { PanelIcon } from '../ui/panelIcons';
import { ChevronDown, ChevronRight, Eye, Library, Reads, X } from '../ui/Icons';
import { AnalysisStripMenu, HIDDEN_PANELS } from '../tracks/AnalysisStrip';
import { useLibraryAvailable } from './library/LibraryHost';
import { openLibrary, useLibraryStore } from './library/libraryStore';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import { railTileColor } from '../../utils/railTileColor';
import { isSandboxPage } from '../../utils/sandbox';

/** The Library's colour (as its strip chip, AnalysisStrip's LIBRARY_CHIP_COLOR). */
const LIBRARY_COLOR = '#0369a1';
const TOOLTIP_ID = 'panel-rail-tooltip';
const HOVER_DELAY_MS = 300;
const LONG_PRESS_MS = 450;

type Tile =
  | { kind: 'panel'; key: string; contentType: string; name: string; description: string; color: string; open: boolean; minimized: boolean; separator: boolean; preview?: string }
  | { kind: 'library'; key: string; name: string; description: string; color: string; open: boolean; separator: boolean }
  | { kind: 'dataset'; key: string; panelId: string; name: string; description: string; color: string; separator: boolean };

/** A group's header (folds and unfolds it) and, folded, its colour strip (one segment per tile; a click unfolds). */
type GroupItem =
  | { kind: 'header'; key: string; group: RailGroup; name: string; folded: boolean; locked: boolean; separator: boolean }
  | { kind: 'strip'; key: string; group: RailGroup; name: string; description: string; colors: string[]; launchers: string[]; separator: boolean };

type Launcher = Tile | GroupItem;

/** Whether a group shows folded, given whether it holds an open panel (default: never folded). */
export type RailFoldFn = (group: RailGroup, hasOpenPanel: boolean) => boolean;

interface Tip { key: string; name: string; description: string; rect: DOMRect; pinned?: boolean; preview?: string }

/** The launcher groups the strip would show (same hidden panels, same data-dependent ones). */
export function useLauncherGroups(): { allGroups: GroupedPlugins[]; visibleGroups: GroupedPlugins[] } {
  const panels = useBrowserStore(s => s.panels);
  const hiddenStripPanels = useBrowserStore(s => s.hiddenStripPanels);
  const dafcLoaded = useDafcStore(s => s.dafcLoaded);
  // Settings → Show preview features adds or takes away the Preview panels' tiles.
  const previews = usePreviewsEnabled();
  // The meta-locus: panels that need a real genome position are not offered (features/metaLocus).
  const metaView = useBrowserStore(s => isMetaChrom(s.chrom));
  // The hub workspace flag retires the Find panels' tiles (3.2), unless their shortcuts are kept.
  const retired = useRetiredFindTiles();
  return useMemo(() => {
    const contactPanelOpen = panels.some(panel => panel.contentType === 'contact-map');
    // Contacts only once a contact map is loaded (as in the strip).
    const needsData = (contentType: string) => contentType === 'contact-map' && !dafcLoaded && !contactPanelOpen;
    const allGroups = getGroupedAnalysisPanels()
      .map(g => ({ ...g, plugins: g.plugins.filter(p => !HIDDEN_PANELS.has(p.contentType) && !needsData(p.contentType)
        && !(metaView && META_HIDDEN_PANELS.has(p.contentType))) }))
      .filter(g => g.plugins.length > 0);
    const visibleGroups = allGroups
      .map(g => ({ ...g, plugins: g.plugins.filter(p => !hiddenStripPanels.has(p.contentType)) }))
      .filter(g => g.plugins.length > 0);
    return { allGroups, visibleGroups };
  }, [panels, hiddenStripPanels, dafcLoaded, previews, metaView, retired]);
}

/**
 * The rail in order: each group's header, then its tiles (or, folded, its colour strip); the Library right after
 * Tracks in Data. `folded` says which groups fold (railFoldStore + window height).
 */
export function railLaunchers(
  groups: GroupedPlugins[],
  panels: ReturnType<typeof useBrowserStore.getState>['panels'],
  opts: { library: boolean; libraryOpen: boolean; datasets: ReturnType<typeof useBrowserStore.getState>['datasets']; folded?: RailFoldFn; autoFold?: boolean },
): Launcher[] {
  const out: Launcher[] = [];
  const library: Tile | null = opts.library ? {
    kind: 'library', key: 'library', name: 'Library', separator: false,
    description: 'Your datasets: search, tag and reopen them.', color: LIBRARY_COLOR, open: opts.libraryOpen,
  } : null;
  const byGroup: Array<{ group: RailGroup; label: string; tiles: Tile[] }> = groups.map(group => {
    const tiles: Tile[] = [];
    group.plugins.forEach(plugin => {
      const open = Boolean(findOpenAnalysisPanel(panels, plugin.contentType));
      const minimized = !open && panels.some(p => p.contentType === plugin.contentType && p.collapsed);
      tiles.push({
        kind: 'panel', key: plugin.contentType, contentType: plugin.contentType,
        name: getAnalysisPanelLabel(plugin.contentType), description: plugin.description ?? '',
        color: plugin.headerColor, open, minimized, separator: false,
        ...(plugin.preview ? { preview: plugin.preview } : {}),
      });
      if (library && plugin.contentType === 'track-browser') tiles.push(library);
    });
    return { group: group.group, label: group.label, tiles };
  });
  if (library && !byGroup.some(g => g.tiles.includes(library))) {
    // Tracks hidden: the Library heads Data (a Data group of its own when every Data panel is hidden).
    const data = byGroup.find(g => g.group === 'data');
    if (data) data.tiles.unshift(library);
    else {
      const order: RailGroup[] = ['find', 'reads', 'variants', 'compare'];
      const at = byGroup.filter(g => order.includes(g.group)).length;
      byGroup.splice(at, 0, { group: 'data', label: RAIL_GROUP_LABELS.data, tiles: [library] });
    }
  }
  byGroup.forEach(({ group, label, tiles }, gi) => {
    // An open panel, or a minimized one (its tile, with its dot, is the way back), keeps its group unfolded.
    const hasOpen = tiles.some(t => t.kind === 'panel' && (t.open || t.minimized));
    const wouldFold = opts.folded ? opts.folded(group, false) : false;
    const folded = opts.folded ? opts.folded(group, hasOpen) : false;
    out.push({ kind: 'header', key: `group-${group}`, group, name: label, folded, locked: wouldFold && !folded, separator: gi > 0 });
    if (folded) {
      out.push({
        kind: 'strip', key: `group-${group}-strip`, group, name: `${label} panels`,
        description: `Folded: ${tiles.map(t => t.name).join(', ')}. Click to show them.`,
        colors: tiles.map(t => t.color), launchers: tiles.map(t => (t.kind === 'panel' ? t.contentType : t.kind)), separator: false,
      });
    } else {
      out.push(...tiles);
    }
  });
  // Minimized dataset panels are not here: they are labels in the minimized-panels bar (components/tracks/MinimizedBar).
  return out;
}

/** The window's height, kept up to date (the default folds follow it). */
function useWindowHeight(): number {
  const [h, setH] = useState(() => (typeof window !== 'undefined' ? window.innerHeight : 900));
  useEffect(() => {
    const onResize = () => setH(window.innerHeight);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return h;
}

/** The panel's full name and what it does, left of the rail (never off the window). */
function RailTooltip({ tip }: { tip: Tip }) {
  const ref = useRef<HTMLDivElement>(null);
  const [top, setTop] = useState(tip.rect.top);
  useLayoutEffect(() => {
    const h = ref.current?.offsetHeight ?? 0;
    const centre = tip.rect.top + tip.rect.height / 2;
    setTop(Math.max(8, Math.min(window.innerHeight - h - 8, centre - h / 2)));
  }, [tip]);
  return createPortal(
    <div
      ref={ref}
      id={TOOLTIP_ID}
      role="tooltip"
      data-testid="panel-rail-tooltip"
      className="pointer-events-none fixed z-[10000] max-w-[260px] rounded-fb bg-brand-950/95 px-2.5 py-1.5 text-left text-slate-50 shadow-dropdown ring-1 ring-white/10 dark:bg-dark-elevated"
      style={{ top, right: Math.max(8, window.innerWidth - tip.rect.left + 8), maxWidth: Math.min(260, Math.max(140, tip.rect.left - 16)) }}
    >
      <div className="flex items-center gap-1.5 text-[12px] font-semibold leading-4">{tip.name}{tip.preview && <PreviewBadge feature={tip.preview} />}</div>
      {tip.description && <div className="mt-0.5 text-[11px] leading-snug text-slate-300">{tip.description}</div>}
    </div>,
    document.body,
  );
}

/** One-time hint the first time the rail shows its launchers (per viewer). */
function RailCoachMark({ anchor, onDismiss }: { anchor: HTMLElement; onDismiss: () => void }) {
  const [rect, setRect] = useState(() => anchor.getBoundingClientRect());
  useEffect(() => {
    const update = () => setRect(anchor.getBoundingClientRect());
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, [anchor]);
  return createPortal(
    <div
      role="note"
      data-testid="panel-rail-coach"
      // Never in the way: clicks go through it to what is below (only its × takes them).
      className="pointer-events-none fixed z-[70] w-[220px] rounded-fb-lg border border-line bg-white px-3 py-2 text-[12px] text-ink shadow-dropdown dark:border-white/10 dark:bg-dark-surface dark:text-gray-100 dark:shadow-dropdown-dark"
      style={{ top: Math.max(8, Math.min(window.innerHeight - 120, rect.top - 6)), right: Math.max(8, window.innerWidth - rect.left + 10) }}
    >
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="font-semibold">Analysis panels</div>
          <div className="mt-0.5 text-[11px] leading-snug text-ink-secondary dark:text-gray-300">
            Hover or focus a coloured tile for its name; click it to open the panel.
            Prefer the classic strip above the reads? Settings › Reads &amp; Display › Analysis panels.
          </div>
        </div>
        <button type="button" className="fb-rail-btn pointer-events-auto h-5 w-5 shrink-0" aria-label="Dismiss the panel launcher hint" onClick={onDismiss} data-testid="panel-rail-coach-dismiss">
          <X size={12} aria-hidden="true" />
        </button>
      </div>
    </div>,
    document.body,
  );
}

export function PanelRail() {
  const { panels, datasets, openAnalysisPanel, closeAnalysisPanel, setPanelCollapsed } = useBrowserStore(useShallow(s => ({
    panels: s.panels, datasets: s.datasets,
    openAnalysisPanel: s.openAnalysisPanel, closeAnalysisPanel: s.closeAnalysisPanel,
    setPanelCollapsed: s.setPanelCollapsed,
  })));
  const { allGroups, visibleGroups } = useLauncherGroups();
  const libraryAvailable = useLibraryAvailable();
  const libraryOpen = useLibraryStore(s => s.open);
  // The linked (split) views draw no analysis panels (TrackContainerSplitView): their tiles wait.
  const viewMode = useBrowserStore(s => s.viewMode);
  const dafcLoaded = useDafcStore(s => s.dafcLoaded);
  const splitView = (viewMode === 'linked' && dafcLoaded) || viewMode === 'linkedSplit';
  const coachSeen = usePanelLauncherStore(s => s.coachSeen);
  const dismissCoach = usePanelLauncherStore(s => s.dismissCoach);
  const foldOverrides = useRailFoldStore(s => s.folds);
  const autoFold = useRailFoldStore(s => s.autoFold);
  const setFolded = useRailFoldStore(s => s.setFolded);
  const heightPx = useWindowHeight();
  const launchers = useMemo(() => {
    const folded: RailFoldFn = (group, hasOpenPanel) => isRailGroupFolded(group, {
      overrides: foldOverrides, heightPx, openGroups: hasOpenPanel ? new Set([group]) : undefined,
      params: { ...DEFAULT_RAIL_FOLD_PARAMS, railAutoFold: autoFold },
    });
    return railLaunchers(visibleGroups, panels, { library: libraryAvailable, libraryOpen, datasets, folded });
  }, [visibleGroups, panels, libraryAvailable, libraryOpen, datasets, foldOverrides, heightPx, autoFold]);
  /** A group just unfolded from its strip: focus its first tile once it shows. */
  const focusGroupRef = useRef<RailGroup | null>(null);
  useEffect(() => {
    const g = focusGroupRef.current;
    if (!g) return;
    focusGroupRef.current = null;
    // The tile right after the group's header.
    const next = listRef.current?.querySelector(`[data-rail-group-header="${g}"]`)?.nextElementSibling;
    next?.querySelector<HTMLButtonElement>('button[data-rail-tile]')?.focus();
  }, [launchers]);

  const [tip, setTip] = useState<Tip | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuAnchor, setMenuAnchor] = useState<DOMRect | null>(null);
  const [fades, setFades] = useState({ top: false, bottom: false });
  const [captionEl, setCaptionEl] = useState<HTMLElement | null>(null);
  const hoverTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pressTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  /** The tile whose long press showed its name: that touch's click doesn't also open it. */
  const longPressed = useRef<string | null>(null);
  /** The tile is being pressed (its focus is not keyboard focus). */
  const pointerFocus = useRef(false);
  const listRef = useRef<HTMLDivElement>(null);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuByKeyboard = useRef(false);
  // The popup is placed from its button: a resize closes it rather than leave it adrift.
  useEffect(() => {
    if (!menuOpen) return;
    if (menuByKeyboard.current) menuRef.current?.querySelector<HTMLElement>('input, button')?.focus();
    const onResize = () => setMenuOpen(false);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [menuOpen]);

  const clearHover = () => {
    if (hoverTimer.current) clearTimeout(hoverTimer.current);
    hoverTimer.current = null;
  };
  const clearPress = () => {
    if (pressTimer.current) clearTimeout(pressTimer.current);
    pressTimer.current = null;
  };
  useEffect(() => () => { clearHover(); clearPress(); }, []);
  // (A blur of the tile focused before a long press must not cancel that press.)
  const hideTip = useCallback(() => { clearHover(); setTip(null); }, []);
  // Escape closes the tooltip; scrolling the rail moves it away.
  useEffect(() => {
    if (!tip) return;
    // Escape closes the tooltip only (not also the selection behind it: useKeyboardShortcuts skips handled keys).
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { e.preventDefault(); hideTip(); } };
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', hideTip);
    return () => {
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('resize', hideTip);
    };
  }, [tip, hideTip]);

  // Top/bottom fades when the launchers scroll (a small window).
  const updateFades = useCallback(() => {
    const el = listRef.current;
    if (!el) return;
    const top = el.scrollTop > 1;
    const bottom = el.scrollTop + el.clientHeight < el.scrollHeight - 1;
    setFades(prev => (prev.top === top && prev.bottom === bottom ? prev : { top, bottom }));
  }, []);
  useEffect(() => {
    updateFades();
    const el = listRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(updateFades);
    ro.observe(el);
    return () => ro.disconnect();
  }, [updateFades, launchers.length]);

  // The chevrons at the ends: scroll most of a screenful of tiles in.
  const scrollList = (direction: 1 | -1) => {
    const el = listRef.current;
    if (!el) return;
    el.scrollBy({ top: direction * Math.max(36, el.clientHeight - 48), behavior: 'smooth' });
  };

  // The hint waits while the settings sidebar is open (it would sit over it), and an
  // analysis panel opened any other way (palette, toolbar) means the panels were found.
  const sidebarOpen = useBrowserStore(s => s.sidebarOpen);
  // Any analysis panel, whether or not its launcher is shown (Panels menu).
  const anyPanelOpen = panels.some(p => p.contentType !== 'dataset' && !p.collapsed);
  // Any panel opened while the hint is up (split panels, a copy, another dataset) means panels were found too, and
  // the hint would sit over their headers' actions (usability audit SV-8).
  const datasetPanelCount = panels.filter(p => p.contentType === 'dataset' && !p.collapsed).length;
  // (counted from when the hint first shows: datasets still opening at startup don't count)
  const firstDatasetPanelCount = useRef<number | null>(null);
  const morePanels = panels.some(p => p.readSubset) || (firstDatasetPanelCount.current !== null && datasetPanelCount > firstDatasetPanelCount.current);
  useEffect(() => {
    if (!coachSeen && (anyPanelOpen || morePanels)) dismissCoach();
  }, [coachSeen, anyPanelOpen, morePanels, dismissCoach]);
  // Coach popup retired in 3.2: hover tooltips + the 3.2 What's new card cover discovery without cluttering the reads.
  const showCoach = false;

  const activate = (item: Tile | Extract<GroupItem, { kind: 'strip' }>) => {
    if (!coachSeen) dismissCoach();
    hideTip();
    if (item.kind === 'strip') {
      // A folded group's strip: unfold it (remembered) and move to its first tile.
      focusGroupRef.current = item.group;
      setFolded(item.group, false);
      return;
    }
    if (item.kind === 'library') { openLibrary(); return; }
    if (item.kind === 'dataset') { setPanelCollapsed(item.panelId, false); return; }
    if (splitView) return;
    // As the strip's chip: bring a panel behind another drawer tab forward, else open or close it.
    const open = findOpenAnalysisPanel(panels, item.contentType);
    if (open && showDrawerPanel(open.id)) return;
    if (open) closeAnalysisPanel(open.id);
    else openAnalysisPanel(item.contentType as Parameters<typeof openAnalysisPanel>[0]);
  };

  const tipFor = (item: Tile | Extract<GroupItem, { kind: 'strip' }>, el: HTMLElement, pinned = false): Tip => {
    let description = item.description;
    if (item.kind === 'panel' && item.open) description = `${description}${description ? ' ' : ''}Open: click to close.`;
    if (item.kind === 'panel' && item.minimized) description = `${description}${description ? ' ' : ''}Minimized: click to restore.`;
    if (item.kind === 'panel' && splitView) description = `${description}${description ? ' ' : ''}Not in the linked split view: switch back to panels to open it.`;
    return { key: item.key, name: item.name, description, rect: el.getBoundingClientRect(), pinned,
      ...(item.kind === 'panel' && item.preview ? { preview: item.preview } : {}) };
  };

  const tileHandlers = (item: Tile | Extract<GroupItem, { kind: 'strip' }>) => ({
    onPointerEnter: (e: React.PointerEvent<HTMLButtonElement>) => {
      if (e.pointerType === 'touch') return;
      const el = e.currentTarget;
      if (hoverTimer.current) clearTimeout(hoverTimer.current);
      // Moving along the rail with a tooltip up: the next one shows at once.
      if (tip) { setTip(tipFor(item, el)); return; }
      hoverTimer.current = setTimeout(() => setTip(tipFor(item, el)), HOVER_DELAY_MS);
    },
    onPointerLeave: (e: React.PointerEvent<HTMLButtonElement>) => {
      if (e.pointerType === 'touch') return;
      hideTip();
    },
    onFocus: (e: React.FocusEvent<HTMLButtonElement>) => {
      // Keyboard focus: at once (a press focuses too; hover and long press handle that).
      if (pointerFocus.current) { pointerFocus.current = false; return; }
      setTip(tipFor(item, e.currentTarget));
    },
    onBlur: () => hideTip(),
    onPointerDown: (e: React.PointerEvent<HTMLButtonElement>) => {
      pointerFocus.current = true;
      longPressed.current = null;
      clearPress();
      if (e.pointerType !== 'touch') return;
      const el = e.currentTarget;
      pressTimer.current = setTimeout(() => {
        pressTimer.current = null;
        longPressed.current = item.key;
        setTip(tipFor(item, el, true));
        clearHover();
        hoverTimer.current = setTimeout(() => setTip(null), 2500);
      }, LONG_PRESS_MS);
    },
    onPointerUp: () => {
      clearPress();
      // The press's focus has happened by now; the next focus may be the keyboard's.
      setTimeout(() => { pointerFocus.current = false; }, 0);
    },
    onPointerCancel: () => {
      // Cancelled (a scroll took over): no click follows, so nothing is left to swallow.
      clearPress();
      longPressed.current = null;
      pointerFocus.current = false;
    },
    onContextMenu: (e: React.MouseEvent) => { if (longPressed.current === item.key) e.preventDefault(); },
    onClick: () => {
      pointerFocus.current = false;
      const pressed = longPressed.current;
      longPressed.current = null;
      // A long press on this tile showed its name: that touch doesn't also open the panel.
      if (pressed === item.key) return;
      activate(item);
    },
  });

  // Up/Down move between the tiles (Tab still reaches each one).
  const onListKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') return;
    const tiles = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('button[data-rail-tile]') ?? []);
    const at = tiles.indexOf(document.activeElement as HTMLButtonElement);
    if (at < 0) return;
    e.preventDefault();
    e.stopPropagation();
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? tiles.length - 1
      : (at + (e.key === 'ArrowDown' ? 1 : tiles.length - 1)) % tiles.length;
    tiles[next]?.focus();
  };

  const closeMenu = useCallback(() => {
    setMenuOpen(false);
    if (menuButtonRef.current && document.activeElement && document.activeElement !== document.body
      && !menuButtonRef.current.contains(document.activeElement)) {
      menuButtonRef.current.focus();
    }
  }, []);

  const groupItem = (item: GroupItem): ReactNode => {
    if (item.kind === 'header') {
      const short = RAIL_GROUP_SHORT[item.group];
      const title = item.locked
        ? `${item.name}: stays unfolded while one of its panels is open`
        : item.folded ? `${item.name} panels (folded): click to show them` : `${item.name} panels: click to fold them to a colour strip`;
      return (
        <button
          key={item.key}
          type="button"
          data-testid={`panel-rail-group-${item.group}`}
          data-rail-group-header={item.group}
          aria-expanded={!item.folded}
          aria-label={`${item.name} panels`}
          title={title}
          onClick={() => { hideTip(); setFolded(item.group, !item.folded); }}
          className={`fb-rail-group-header ${item.separator ? 'mt-1' : ''}`}
        >
          <span>{short}</span>
          {item.folded ? <ChevronRight size={8} aria-hidden="true" /> : <ChevronDown size={8} aria-hidden="true" />}
        </button>
      );
    }
    return (
      <button
        key={item.key}
        type="button"
        data-testid={`panel-rail-group-${item.group}-strip`}
        data-rail-group-strip={item.group}
        data-rail-group-panels={item.launchers.join(' ')}
        aria-label={`Show the ${item.name}`}
        aria-describedby={tip?.key === item.key ? TOOLTIP_ID : undefined}
        className="fb-rail-group-strip"
        {...tileHandlers(item)}
      >
        <span className="fb-rail-group-strip-bar" aria-hidden="true">
          {item.colors.map((c, i) => <span key={i} style={{ background: railTileColor(c) }} />)}
        </span>
      </button>
    );
  };

  const tile = (item: Tile): ReactNode => {
    const shade = railTileColor(item.color);
    const pressed = item.kind === 'dataset' ? undefined : item.open;
    const testId = item.kind === 'panel' ? `panel-rail-${item.contentType}` : item.kind === 'library' ? 'panel-rail-library' : `panel-rail-restore-${item.panelId}`;
    return (
      <div key={item.key} className="flex w-full flex-col items-center">
        {item.separator && <div className="my-1 h-px w-4 bg-line dark:bg-white/10" aria-hidden="true" />}
        <button
          type="button"
          data-rail-tile=""
          data-testid={testId}
          data-panel-launcher={item.kind === 'panel' ? item.contentType : item.kind}
          {...(item.kind === 'dataset' ? { 'data-panel-restore-id': item.panelId, 'data-tour': 'panel-expand' } : {})}
          aria-label={item.kind === 'dataset' ? `Restore ${item.name}` : item.kind === 'panel' && item.preview ? `${item.name} (Preview)` : item.name}
          aria-pressed={pressed}
          aria-haspopup={item.kind === 'library' ? 'dialog' : undefined}
          aria-disabled={item.kind === 'panel' && splitView ? true : undefined}
          aria-describedby={tip?.key === item.key ? TOOLTIP_ID : undefined}
          className={`fb-rail-tile ${item.kind === 'dataset' ? 'fb-rail-tile-round' : ''} ${item.kind === 'panel' && splitView ? 'opacity-40' : ''}`}
          style={{ '--tile': shade, '--tile-ring': item.color } as CSSProperties}
          {...tileHandlers(item)}
        >
          <span className="fb-rail-tile-face">
            {item.kind === 'panel' && <PanelIcon contentType={item.contentType} size={16} />}
            {item.kind === 'library' && <Library size={16} aria-hidden="true" />}
            {item.kind === 'dataset' && <Reads size={14} aria-hidden="true" />}
          </span>
          {item.kind === 'panel' && item.minimized && <span className="fb-rail-tile-dot" aria-hidden="true" />}
          {item.kind === 'panel' && item.preview && <span className="fb-rail-tile-preview" data-testid="panel-rail-preview-badge" aria-hidden="true">P</span>}
        </button>
      </div>
    );
  };

  return (
    <nav
      aria-label="Analysis panels"
      data-testid="panel-rail"
      className="relative flex min-h-0 w-full flex-1 flex-col items-center"
    >
      <div ref={setCaptionEl} className="mt-1.5 flex w-full shrink-0 flex-col items-center" aria-hidden="true">
        <div className="h-px w-6 bg-line dark:bg-white/10" />
        <div className="mt-1 select-none text-[10px] font-medium leading-3 text-ink-muted dark:text-gray-400">Panels</div>
      </div>
      <div className="relative mt-1 flex min-h-0 w-full flex-1 flex-col">
        <div
          ref={listRef}
          onScroll={() => { updateFades(); if (tip) hideTip(); }}
          onKeyDown={onListKeyDown}
          className="fb-rail-scroll flex min-h-0 w-full flex-1 flex-col items-center gap-1 overflow-y-auto overflow-x-hidden py-1"
          data-testid="panel-rail-launchers"
        >
          {launchers.map(item => (item.kind === 'header' || item.kind === 'strip' ? groupItem(item) : tile(item)))}
          {/* Lab build, previews off: a Preview panel has a tile here saying so (N8). */}
          <PreviewRailHint />
        </div>
        {/* More launchers above or below (a small window): a fade and a chevron that scrolls them in. */}
        {fades.top && (
          <button
            type="button"
            tabIndex={-1}
            aria-label="Show the panels above"
            onClick={() => scrollList(-1)}
            className="fb-rail-more absolute inset-x-0 top-0 bg-gradient-to-b from-surface-sunken via-surface-sunken/90 to-transparent dark:from-dark-bg dark:via-dark-bg/90"
            data-testid="panel-rail-fade-top"
          >
            <ChevronDown size={12} className="rotate-180" aria-hidden="true" />
          </button>
        )}
        {fades.bottom && (
          <button
            type="button"
            tabIndex={-1}
            aria-label="Show more panels"
            onClick={() => scrollList(1)}
            className="fb-rail-more absolute inset-x-0 bottom-0 bg-gradient-to-t from-surface-sunken via-surface-sunken/90 to-transparent dark:from-dark-bg dark:via-dark-bg/90"
            data-testid="panel-rail-fade-bottom"
          >
            <ChevronDown size={12} aria-hidden="true" />
          </button>
        )}
      </div>
      {/* Which launchers the rail shows (the strip's Panels menu). */}
      <button
        ref={menuButtonRef}
        type="button"
        className={`fb-rail-btn mt-1 shrink-0 ${menuOpen ? 'fb-icon-btn-active' : ''}`}
        title="Choose which panels the rail shows"
        aria-label="Choose which panels the rail shows"
        aria-haspopup="dialog"
        aria-expanded={menuOpen}
        data-testid="panel-rail-configure"
        // The menu closes on a press outside it: this button toggles it instead.
        onMouseDown={e => { if (menuOpen) e.stopPropagation(); }}
        onClick={e => {
          setMenuAnchor(e.currentTarget.getBoundingClientRect());
          // Opened from the keyboard (no pointer): focus moves into it.
          menuByKeyboard.current = e.detail === 0;
          setMenuOpen(open => !open);
        }}
      >
        <Eye size={15} aria-hidden="true" />
      </button>
      {menuOpen && menuAnchor && createPortal(
        <div
          ref={menuRef}
          role="dialog"
          aria-label="Choose which panels the rail shows"
          className="fixed z-[60] overflow-y-auto"
          style={{
            right: Math.max(8, window.innerWidth - menuAnchor.left + 6),
            bottom: Math.max(8, window.innerHeight - menuAnchor.bottom),
            maxHeight: Math.max(160, menuAnchor.bottom - 8),
          }}
          data-testid="panel-rail-menu"
        >
          <AnalysisStripMenu allGroups={allGroups} onClose={closeMenu} title="Rail panels" className="relative" />
        </div>,
        document.body,
      )}
      {tip && <RailTooltip tip={tip} />}
      {showCoach && captionEl && <RailCoachMark anchor={captionEl} onDismiss={dismissCoach} />}
    </nav>
  );
}
